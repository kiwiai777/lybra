from __future__ import annotations

import contextlib
import json
import os
import re
import time
from tools.aipos_cli.clock import iso_z
from pathlib import Path
from typing import Any, Iterator

from tools.schema_loader import get_config_port

# AIPOS-R4B-1 → AIPOS-F106 件②(M3): 端口缺省值唯一来源 = schema/config.schema.json ports(board_default / gate_default),
# 经 tools/schema_loader.get_config_port() 读取。原「为规避 editable-install namespace package 而保留的常量镜像」已无必要
# (AIPOS-R4B-1 FIX-2 已让 tools 成为普通 package, board_login / http_sse / confirm_client 均模块级读取), 镜像字面删除。
CONFIG_RELATIVE_PATH = Path(".lybra") / "config.json"
DEFAULT_BOARD_HOST = "127.0.0.1"
DEFAULT_BOARD_PORT = get_config_port("board_default")
DEFAULT_MCP_HOST = "127.0.0.1"
DEFAULT_MCP_PORT = get_config_port("gate_default")  # 门进程即 MCP 服务: 同一个端口事实(原 mcp_server_default 键已合并)

# AIPOS-224 (governance home, Slice 0): home-root + active-project resolution.
# This block is ADDITIVE and UNWIRED — no existing resolver/caller behaviour changes in this
# slice. (AIPOS-F117: the v1 writer default_workspace_config()/write_workspace_config() had zero product
# callers and was deleted; .lybra/config.json is an optional hand-written override read by workspace_runtime_config.) Pure functions, fail-closed, stdlib only.
DEFAULT_HOME_ROOT = Path("~/.lybra/projects")
HOME_ROOT_ENV = "LYBRA_HOME_ROOT"
ACTIVE_PROJECT_ENV = "LYBRA_ACTIVE_PROJECT"
# AIPOS-F106 件③(M15): 治理工作区根的环境变量统一为 LYBRA_WORKSPACE_ROOT(与 config.schema identity_resolution.keys.workspace_root
# 及其余 LYBRA_* 同名族)。旧名 AIPOS_WORKSPACE_ROOT 只在 workspace_root_from_env 这一个兼容读取点识别并打废弃告警;
# 产品代码只写新名(serve 子进程 / board / mcp 进程内设置), 其余读取一律经本函数。两名均在 config.schema environment_variables 声明。
WORKSPACE_ROOT_ENV = "LYBRA_WORKSPACE_ROOT"
LEGACY_WORKSPACE_ROOT_ENV = "AIPOS_WORKSPACE_ROOT"
_LEGACY_WORKSPACE_ROOT_WARNED: set[str] = set()


def workspace_root_from_env(env: dict[str, str] | None = None) -> tuple[str | None, str | None]:
    """AIPOS-F106 件③: 工作区根环境变量唯一读取口 → (原始值, 变量名); 都未设 = (None, None)。

    新名 LYBRA_WORKSPACE_ROOT 优先; 只有旧名 AIPOS_WORKSPACE_ROOT 时照用并向 stderr 打一次废弃告警(每个值一次);
    两名并存且不同 = 用新名并告警旧名被忽略。"""
    import sys

    source_env = env if env is not None else os.environ
    new_value = str(source_env.get(WORKSPACE_ROOT_ENV) or "").strip()
    legacy_value = str(source_env.get(LEGACY_WORKSPACE_ROOT_ENV) or "").strip()
    if legacy_value and legacy_value != new_value and legacy_value not in _LEGACY_WORKSPACE_ROOT_WARNED:
        _LEGACY_WORKSPACE_ROOT_WARNED.add(legacy_value)
        action = f"已被 {WORKSPACE_ROOT_ENV} 覆盖, 忽略" if new_value else "仍按其值解析"
        print(
            f"Warning: 环境变量 {LEGACY_WORKSPACE_ROOT_ENV} 已废弃(AIPOS-F106), 请改用 {WORKSPACE_ROOT_ENV}; 本次{action}",
            file=sys.stderr,
        )
    if new_value:
        return new_value, WORKSPACE_ROOT_ENV
    if legacy_value:
        return legacy_value, LEGACY_WORKSPACE_ROOT_ENV
    return None, None

# AIPOS-226 (Slice 2): the global Lybra runtime root. Lybra's own runtime state (the
# runtime config that points at the truth home + names the active project, and the role
# tokens) lives here so it NEVER enters a user truth repo. No secrets in config.json.
GLOBAL_LYBRA_DIR = Path("~/.lybra")
GLOBAL_CONFIG_REL = Path("config.json")


def has_workspace_queue(path: Path, *, established: bool = False) -> bool:
    """AIPOS-F88 件②: 治理工作区/项目根「结构识别」的唯一判据——结构签名, 不看路径名(换机器/目录名无关)。

    签名 = 队列根是目录。队列根读声明(project_paths 单一读取口: project.json paths.queue_root, 缺省取
    config.schema configuration_sources.project_json.schema.paths.queue_root.default), 代码不写死。
    established=True: 另要求 project.json 存在(已建项目双标记, AIPOS-226 home 扫描 / 项目注册表 / resolve_project_root)。

    委托方(禁第二实现): enroll_client.is_governance_workspace(②)、enroll_deliver.validate_workspace_root、
    task_loader._has_queue_root、mcp_server 项目注册表扫描、home 候选扫描、governance_workspace_root 结构识别。
    (原 TS 镜像 lybra-loop/loop-context.ts isGovernanceWorkspace 随 lybra-loop 扩展 AIPOS-F91 退役删除; 现仅此一处。)
    """
    root = Path(path)
    if established and not project_json_path(root).is_file():
        return False
    return Path(project_paths(root)["queue_root"]).is_dir()


def _validate_workspace_root(path: Path, *, source: str) -> Path:
    resolved = path.expanduser().resolve()
    if not has_workspace_queue(resolved):
        raise FileNotFoundError(f"{source} does not contain 5_tasks/queue: {resolved}")
    return resolved


def load_workspace_config(config_path: Path, *, shared: bool = False) -> dict[str, Any]:
    """JSON object file (project.json / .lybra/config.json). AIPOS-F229: read through the per-file read cache
    (frontmatter.read_json_cached: unchanged stat identity = not read / decoded again; every call gets its own copy).
    shared=True = the cache's own object without the copy, ONLY for read-only callers that never mutate it nor hand a
    container of it out (project_paths / project_repos: they read a few keys of a project.json that can be 160+ KB)."""
    from tools.aipos_cli.frontmatter import read_json_cached

    try:
        data = read_json_cached(config_path, copy=not shared)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid Lybra workspace config JSON: {config_path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Lybra workspace config must be a JSON object: {config_path}")
    return data


def workspace_root_from_config(config_path: Path) -> Path:
    data = load_workspace_config(config_path)
    raw = str(data.get("workspace_root") or ".").strip()
    root = Path(raw).expanduser()
    if not root.is_absolute():
        root = config_path.parent.parent / root
    return _validate_workspace_root(root, source=f"Lybra config {config_path}")


def find_workspace_config(start: Path | None = None, *, env: dict[str, str] | None = None) -> Path | None:
    """自 start(缺省 cwd)向上首个工作区内 `.lybra/config.json`。

    AIPOS-F221 件①: 全局运行时配置(global_config_path(env), 即 ~/.lybra/config.json, 带 home_root / active_project)不是工作区内
    配置——向上查找路过它一律跳过(原样命中即被当作「工作区内 v2 配置」走 home 模型取活动项目, 非活动项目治理根下解析成活动项目的病根之一)。
    全局配置只经 load_global_config 读(home 模型最末一级)。"""
    current = (start or Path.cwd()).expanduser().resolve()
    if current.is_file():
        current = current.parent
    global_path = global_config_path(env)
    global_resolved = global_path.expanduser().resolve() if global_path is not None else None
    for candidate in [current, *current.parents]:
        config_path = candidate / CONFIG_RELATIVE_PATH
        if config_path.is_file():
            if global_resolved is not None and config_path.resolve() == global_resolved:
                continue  # 全局运行时配置, 不是工作区内配置(AIPOS-F221 件①)
            return config_path
    return None


def resolve_workspace_root(
    start: Path | None = None,
    *,
    explicit_root: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    """Resolve the project/workspace root.

    Thin wrapper over ``resolve_workspace_context`` (the single AIPOS-226 precedence ladder);
    returns only the project root for the many existing callers. Behavior is byte-identical to
    the pre-AIPOS-227 implementation.
    """
    return resolve_workspace_context(start, explicit_root=explicit_root, env=env)[0]


def resolve_workspace_context(
    start: Path | None = None,
    *,
    explicit_root: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[Path, Path | None]:
    """Resolve ``(project_root, home_root)``.

    ``home_root`` is the survivable truth home **when the home model resolves the workspace**, else ``None`` for the
    explicit / env / located-governance-root / workstation paths (R-1: ``None`` home_root unambiguously means the home model
    was NOT the resolution path).

    AIPOS-F221 件①: 无显式根时委托 F144 治理根解析唯一实现 resolve_governance_root(禁第二份梯子)——序: 环境变量
    LYBRA_WORKSPACE_ROOT(旧名废弃兼容)/ LYBRA_HOME_ROOT(进程级显式 home 模型声明, 原梯第 3 级不变)> 当前目录(start)向上首个治理根(声明的队列根; 存量无 project.json 的队列根同认)>
    工位 .lybra/connection.json 声明的治理根 > 都不在才走 AIPOS-226 home 模型(_home_model_context: LYBRA_HOME_ROOT / 工作区内
    v2·v1 配置 / 全局 ~/.lybra/config.json home_root)。原 AIPOS-226 梯自 cwd 向上先撞到全局 ~/.lybra/config.json 即进 home 模型、
    盖过所在治理根(非活动项目根下 audit-verdict 去活动项目找凭据), 已随委托修正; 解析不出 = FileNotFoundError(拒因原文)。
    explicit_root / 环境变量两级保留原校验与原文案(FileNotFoundError「... does not contain 5_tasks/queue」)。
    """
    source_env = env if env is not None else os.environ
    if explicit_root:
        return _validate_workspace_root(Path(explicit_root), source="--workspace-root"), None

    raw_env_root, env_name = workspace_root_from_env(source_env)
    if raw_env_root:
        return _validate_workspace_root(Path(raw_env_root), source=str(env_name)), None
    if str(source_env.get(HOME_ROOT_ENV) or "").strip():
        # 进程级显式声明 LYBRA_HOME_ROOT(门 home-root 单门模式等, service_mode)与 LYBRA_WORKSPACE_ROOT 同属「环境变量」档, 照旧先于
        # 所在治理根走 home 模型(原梯第 3 级, 行为不变); 本卡修的是向上查找撞到的全局 ~/.lybra/config.json(环境里的默认配置, 非显式声明)
        return _home_model_context(start, source_env)

    try:
        hit = resolve_governance_root(None, start=start, env=source_env, established=False, declared_sources=True,
                                      allow_active_project=True)
    except ProjectTargetError as exc:
        raise FileNotFoundError(str(exc)) from exc
    return hit["project_root"], hit.get("home_root")


def _home_model_context(start: Path | None, env: dict[str, str]) -> tuple[Path, Path | None]:
    """AIPOS-226 home 模型(全局视图; 只由 resolve_governance_root 第 5 级「不在任何治理根内」时调用, AIPOS-F221 件①由原
    resolve_workspace_context 梯拆出, 非第二份梯子)。序(高 → 低):
      1. LYBRA_HOME_ROOT env                         -> home model
      2. 工作区内 .lybra/config.json(向上, find_workspace_config; 全局 ~/.lybra/config.json 不算, AIPOS-F221)
           v2(带 home_root)-> 该 home 的活动项目; v1(workspace_root)-> 该根(home_root=None)
      3. 全局 ~/.lybra/config.json .home_root        -> home model
      4. fail closed(FileNotFoundError)
    FIX D — SCHEMA DISTINCTION: 带 home_root 的配置一律走 home 模型, 绝不当 v1 workspace_root 配置读。home 模型解析错
    (PROJECT_NOT_ESTABLISHED / PROJECT_AMBIGUOUS)原样上抛, 不静默回落。"""
    global_config = load_global_config(env)
    if str(env.get(HOME_ROOT_ENV) or "").strip():
        home = resolve_home_root(env=env)
        project = resolve_active_project(home, env=env, global_config=global_config)
        return resolve_project_root(home, project), home
    config_path = find_workspace_config(start, env=env)
    if config_path is not None:
        found_config = load_workspace_config(config_path)
        found_home_root = home_root_from_config(found_config)
        if found_home_root is not None:
            home = resolve_home_root(explicit_root=found_home_root, env=env)
            project = resolve_active_project(home, env=env, config=found_config)
            return resolve_project_root(home, project), home
        return workspace_root_from_config(config_path), None
    if global_config_home_root(global_config) is not None:
        home = resolve_home_root(env=env)
        project = resolve_active_project(home, env=env, global_config=global_config)
        return resolve_project_root(home, project), home
    raise FileNotFoundError("Could not locate Lybra workspace root containing .lybra/config.json or 5_tasks/queue")


#: AIPOS-F117 件①(gap #52): .lybra/config.json 未写 mcp.*_token_env 时的缺省环境变量名(config.schema environment_variables 声明同名)
DEFAULT_TRANSPORT_TOKEN_ENV = "LYBRA_MCP_TOKEN"
DEFAULT_CAPABILITY_TOKEN_ENV = "LYBRA_CAPABILITY_TOKEN"


def workspace_runtime_config(workspace_root: Path, *, strict: bool = True) -> dict[str, Any]:
    """AIPOS-F117 件①(gap #52): 治理根 `.lybra/config.json` 运行时字段(board / mcp 地址与令牌环境变量名)的唯一读取口——
    serve / board / mcp 包装(aipos_cli._config_defaults)与看板运行时状态面(web/board _runtime_config_defaults)同读, 原两份
    逐字段重复的读取 + 缺省删并为此一处。

    该文件是可选的手写覆盖(config.schema configuration_sources.workspace_config 声明其键); 产品不再生成它——原写入方
    write_workspace_config / default_workspace_config 产品零调用方(只剩测试), 随建项目收敛到 `lybra project new`
    (不产此文件)删除。文件缺 = 全取缺省(端口 = config.schema ports 经 get_config_port, 令牌环境变量名 = 上方缺省)。
    文件坏: strict=True(serve 等启动路径)= 原样抛 ValueError(fail-closed); strict=False(只读状态面)= 取缺省并把错误放进
    config_error 供展示(不静默)。返回键: config_path(绝对路径串 / None)、config_error、board_declared(文件写了 board 段)、
    board_url、board_host/port、mcp_host/port、transport_token_env、capability_token_env。
    读取方: aipos_cli._config_defaults(serve/board/mcp 包装); 看板运行时状态面与 board_login.resolve_board_url 两个读者随看板
    (web/ 与 board_login.py)在 AIPOS-F314 删除。"""
    config_path = Path(workspace_root) / CONFIG_RELATIVE_PATH
    config: dict[str, Any] = {}
    config_error: str | None = None
    if config_path.is_file():
        try:
            config = load_workspace_config(config_path)
        except (ValueError, OSError) as exc:
            if strict:
                raise
            config_error = str(exc)
            config = {}
    board = config.get("board") if isinstance(config.get("board"), dict) else {}
    mcp = config.get("mcp") if isinstance(config.get("mcp"), dict) else {}
    return {
        "config_path": str(config_path) if config_path.is_file() else None,
        "config_error": config_error,
        "board_declared": isinstance(config.get("board"), dict),
        "board_url": str(board.get("url") or "").strip() or None,
        "board_host": str(board.get("host") or DEFAULT_BOARD_HOST),
        "board_port": int(board.get("port") or DEFAULT_BOARD_PORT),
        "mcp_host": str(mcp.get("host") or DEFAULT_MCP_HOST),
        "mcp_port": int(mcp.get("port") or DEFAULT_MCP_PORT),
        "transport_token_env": str(mcp.get("transport_token_env") or DEFAULT_TRANSPORT_TOKEN_ENV),
        "capability_token_env": str(mcp.get("capability_token_env") or DEFAULT_CAPABILITY_TOKEN_ENV),
    }


# ---------------------------------------------------------------------------
# AIPOS-224 governance home — Slice 0 resolution core (additive, unwired)
#
# Truth lives in a survivable HOME ROOT (default ~/.lybra/projects) holding one subtree per
# PROJECT. These functions resolve (home, project) -> concrete paths with the precedence and
# fail-closed errors specified in AIPOS-223 §"Resolution algorithm". They are NOT yet wired
# into resolve_workspace_root / find_repo_root / any caller — wiring lands in later slices.
# Per ruling 6, project.json (project root) is the sole authority for code_repo; per M2 there
# is no home-config projects{} map here. No disk is created or moved by this module.
# ---------------------------------------------------------------------------


def home_root_from_config(config: dict[str, Any]) -> Path | None:
    """Read the optional v2 `home_root` field. Absent/blank -> None (legacy preserved)."""
    raw = config.get("home_root")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return Path(text).expanduser()


def active_project_from_config(config: dict[str, Any]) -> str | None:
    """Read the optional v2 `active_project` field. Absent/blank -> None."""
    raw = config.get("active_project")
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _project_candidates(home_root: Path) -> list[str]:
    """Names of immediate subdirs of `home_root` that look like established projects.

    AIPOS-226: the establishment marker is now BOTH `5_tasks/queue` AND `project.json`.
    A directory with a queue but no project.json is NOT a candidate (and vice versa).
    """
    if not home_root.exists():
        return []
    return sorted(
        child.name
        for child in home_root.iterdir()
        if child.is_dir() and has_workspace_queue(child, established=True)
    )


# ---------------------------------------------------------------------------
# AIPOS-226 governance home — Slice 2: global Lybra runtime config (~/.lybra/config.json)
#
# The two-root model keeps Lybra runtime state OUT of the user's truth repo. The global
# config at ~/.lybra/config.json carries {config_version, home_root, active_project} (no
# secrets). These readers mirror the per-config readers above but operate on the GLOBAL
# config dict. `$HOME` is honored via expanduser so tests can patch HOME to a temp dir.
# ---------------------------------------------------------------------------


def global_config_path(env: dict[str, str] | None = None) -> Path | None:
    """Return ~/.lybra/config.json. Honors $HOME (via expanduser) so tests can patch it.

    When an explicit `env` dict is supplied WITHOUT a HOME key, returns None — an explicit env
    is an isolation request (tests / the v1 byte-identical locks), so the resolver must NOT read
    the real user's ~/.lybra. When `env` is None, the process environment (with its real HOME)
    is used via expanduser.
    """
    if env is not None:
        home = str(env.get("HOME") or "").strip()
        if not home:
            return None
        return Path(home) / ".lybra" / GLOBAL_CONFIG_REL
    return (GLOBAL_LYBRA_DIR / GLOBAL_CONFIG_REL).expanduser()


def load_global_config(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Read ~/.lybra/config.json if present (JSON object), else {}."""
    path = global_config_path(env)
    if path is None or not path.is_file():
        return {}
    return load_workspace_config(path)


def global_config_home_root(config: dict[str, Any]) -> Path | None:
    """Read the global config's `home_root` field. Absent/blank -> None."""
    return home_root_from_config(config)


def global_config_active_project(config: dict[str, Any]) -> str | None:
    """Read the global config's `active_project` field. Absent/blank -> None."""
    return active_project_from_config(config)


def set_global_config_value(key: str, value: Any, *, env: dict[str, str] | None = None) -> Path:
    """home 级运行时配置(~/.lybra/config.json)唯一写路径(config.schema configuration_sources.global_config): 只改 key, 保留
    config_version / home_root / 其余键; 文件不存在 = 建 {config_version: 2}。HOME 定位不到 = ValueError(HOME_NOT_RESOLVED)。
    i18n.set_language(AIPOS-F276)同调。(AIPOS-F313: 原 set_active_project 的唯一调用方 = TUI `/project switch`, 随 TUI 退役删除; active_project 同经本口写)"""
    path = global_config_path(env)
    if path is None:
        raise ValueError(f"HOME_NOT_RESOLVED: cannot locate ~/.lybra/config.json to set {key}")
    config = load_global_config(env)
    if not config:
        config = {"config_version": 2}
    config[key] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def resolve_home_root(
    start: Path | None = None,
    *,
    explicit_root: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    """Resolve the survivable home root (container of project subtrees).

    AIPOS-226 §1.3 precedence:
      1. explicit flag (--home-root / --workspace-root)  — treated AS the home
      2. LYBRA_HOME_ROOT env                             (the brand-aligned home env)
      3. ~/.lybra/config.json .home_root                 (global runtime config)
      4. default ~/.lybra/projects                       (need NOT exist — `project new`
                                                           creates project subtrees under it)
    `start` is accepted for signature stability but no longer drives resolution (the v1
    upward/marker home inference moved out of the home model). This function never creates
    anything.
    """
    return resolve_home_root_with_source(explicit_root=explicit_root, env=env)[0]


def resolve_home_root_with_source(
    *,
    explicit_root: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[Path, str]:
    """AIPOS-F92 件②: resolve_home_root 的同一优先级梯(唯一实现), 另返回命中的来源说明(向导 / project new 打印给用户看,
    home 根要改只能经此梯: --home-root > LYBRA_HOME_ROOT > ~/.lybra/config.json home_root > 缺省 ~/.lybra/projects)。"""
    from tools.aipos_cli.i18n import owner_text  # AIPOS-F277: 来源说明 = owner_texts.home_root_source 双语块(str 本身 = 缺省语言, 原文不变)

    source_env = env if env is not None else os.environ
    if explicit_root:
        return Path(explicit_root).expanduser().resolve(), owner_text("home_root_source", "explicit")

    raw_home = str(source_env.get(HOME_ROOT_ENV) or "").strip()
    if raw_home:
        return Path(raw_home).expanduser().resolve(), owner_text("home_root_source", "env", env=HOME_ROOT_ENV)

    configured = global_config_home_root(load_global_config(source_env))
    if configured is not None:
        return configured.expanduser().resolve(), owner_text("home_root_source", "global_config")

    # Default ~/.lybra/projects. Honor a patched HOME in `env` (consistent with
    # global_config_path) so callers/tests can isolate from the real home.
    if env is not None:
        home = str(env.get("HOME") or "").strip()
        if home:
            return Path(home) / ".lybra" / "projects", owner_text("home_root_source", "default")
    return DEFAULT_HOME_ROOT.expanduser(), owner_text("home_root_source", "default")


def resolve_active_project(
    home_root: str | Path,
    *,
    explicit: str | None = None,
    env: dict[str, str] | None = None,
    global_config: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> str:
    """Resolve the active project name (AIPOS-F66: 调用统一解析器).

    AIPOS-226 §1.3 + AIPOS-230 §1a precedence (SEQUENTIAL fallback):
      1. --project / explicit
      2. LYBRA_ACTIVE_PROJECT env
      3. in-workspace config .active_project  (AIPOS-225 Slice-1 dict, if supplied & set)
      4. global ~/.lybra/config.json .active_project  (loaded here if `global_config` is not
         supplied) — reached even when an EMPTY in-workspace config is passed (AIPOS-230 fix)
      5. single-project fallback (exactly one <home>/<child> with 5_tasks/queue AND project.json)
      6. else fail-closed ValueError("PROJECT_AMBIGUOUS: ...")

    AIPOS-F66: 收敛到统一解析器 ProjectResolver。
    """
    from tools.project_resolution import ProjectResolver
    
    source_env = env if env is not None else os.environ
    
    # AIPOS-226 §1.3 优先级: explicit > env > in-workspace config > global > single-project
    # 1. 显式参数
    if explicit:
        return explicit
    
    # 2. env
    env_project = source_env.get("LYBRA_ACTIVE_PROJECT", "").strip() or None
    if env_project:
        return env_project
    
    # 3. in-workspace config
    in_workspace_project = None
    if config is not None:
        in_workspace_project = active_project_from_config(config)
    if in_workspace_project:
        return in_workspace_project
    
    # 4-6: 让 ProjectResolver 处理 global config 和 single-project fallback
    # 传入原始 env(包含 HOME),但 ProjectResolver 会跳过 LYBRA_ACTIVE_PROJECT 检查(因为已在上面处理)
    # 注意:必须传入 source_env 让 load_global_config 能找到 HOME
    return ProjectResolver.resolve_project(
        explicit_project=None,
        home_root=Path(home_root).expanduser().resolve(),
        env={"__skip_env_check__": "true", **source_env},  # 特殊标记 + 保留 HOME 等环境变量
        global_config=global_config  # 可能是 None,让 ProjectResolver 自动加载
    )


def resolve_project_root(home_root: str | Path, project: str) -> Path:
    """Resolve <home>/<project>, asserting the 5_tasks/queue marker.

    Fail-closed FileNotFoundError("PROJECT_NOT_ESTABLISHED: ...") when the project subtree is
    missing — there is NO lazy-create (ruling 2=(a)); the error points at `lybra project new`.
    """
    home = Path(home_root).expanduser().resolve()
    name = str(project).strip()
    if not name:
        raise ValueError("PROJECT_NOT_ESTABLISHED: empty project name")
    root = home / name
    # AIPOS-226: the establishment marker is BOTH 5_tasks/queue AND project.json.
    if not has_workspace_queue(root, established=True):
        raise FileNotFoundError(
            f"PROJECT_NOT_ESTABLISHED: project {name!r} is missing the 5_tasks/queue + "
            f"project.json marker under {home}; run `lybra project new {name}` (no lazy-create)."
        )
    return root


def governance_paths(project_root: str | Path) -> dict[str, Path]:
    """Per-project governance + artifact paths under a resolved project root.

    Ruling 1=B: decision_log is a single file `governance/decision_log.md` (directory-ization
    is a separate later slice). Ruling 7: workspace_artifacts is truth and lives under the
    project root. Returns absolute Paths; not yet consumed (board_adapter adoption is Slice 1).
    AIPOS-F145 件①: 阶段档案目录不在此(原 root/"stage_archive" 字面量删除), 唯一读取口 stage_archive_root(project.json 声明)。
    """
    root = Path(project_root)
    governance = root / "governance"
    return {
        "decision_log": governance / "decision_log.md",
        "workspace_artifacts": root / "workspace_artifacts",
    }


# ---------------------------------------------------------------------------
# AIPOS-226 governance home — Slice 2 (Phase 2a): Owner scaffold + project.json
#
# `project new` / `project set-repo` are LOCAL OWNER scaffolds (ruling 2=a) — not gate
# operations: they mint no token, perform no gate confirm, and the gate has no "create project"
# op. Writing to disk here is intended (the single project-creation entry, AIPOS-F105). project.json is the SOLE authority
# for the project<->code-repo mapping (ruling 6) and carries provenance (M3: project creation
# is non-anonymous). Stdlib only.
# ---------------------------------------------------------------------------

# AIPOS-F104 件②: 原 _QUEUE_STATES 手写副本删除——脚手架预建队列目录读 task_loader.QUEUE_SKELETON_STATES(enums queue_state skeleton 投影;
# task_loader 模块级依赖本模块, 故在调用处惰性导入)


# ---------------------------------------------------------------------------
# AIPOS-335: collaboration_profile schema (AIPOS-304 阶段一)
#
# project.json 新增 collaboration_profile 字段，记录项目协作能力配置。
# 向后兼容：缺字段时不报错，提供默认行为。
# ---------------------------------------------------------------------------

def default_collaboration_profile() -> dict[str, Any]:
    """AIPOS-335: collaboration_profile 默认值(向后兼容现状, 老项目行为零改变)。

    AIPOS-F89 件① M14: 缺省值唯一声明 = config.schema configuration_sources.project_json.schema.collaboration_profile.default
    (原本函数与 flow_description 各写一份缺省, 已收一)。声明缺 = SchemaLoadError(fail-closed)。
    """
    import copy

    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (
        load_schema("config")
        .get("configuration_sources", {})
        .get("project_json", {})
        .get("schema", {})
        .get("collaboration_profile", {})
        .get("default")
    )
    if not isinstance(decl, dict) or not decl:
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.collaboration_profile.default 未声明")
    return copy.deepcopy(decl)


def get_collaboration_profile(project_root: str | Path) -> dict[str, Any]:
    """AIPOS-335: 读取项目的 collaboration_profile, 缺失时返回默认值(逐键补齐部分填写)。

    AIPOS-F89 件① M14: 唯一读取口(flow_description.resolve_collaboration_profile 委托本函数)。
    project.json 不可读 = 精确捕获 + warning + 视为未声明(与 project_paths 同语义, 不静默吞)。
    """
    try:
        project_json = read_project_json(project_root)
    except (OSError, ValueError) as exc:
        import sys

        print(f"Warning: project.json unreadable at {project_root}, using declared default collaboration_profile: {exc}",
              file=sys.stderr)
        project_json = {}
    profile = project_json.get("collaboration_profile")
    result = default_collaboration_profile()
    if isinstance(profile, dict):
        result.update(profile)
    return result


# ---------------------------------------------------------------------------
# AIPOS-338 S5: workspace-level dispatch_mode (auto | manual)
#
# Owner-only switch. Truth lives in project.json (NOT conversation). manual =
# "turn OFF auto-dispatch" (gate guidance surfaces it; the pump that refused under
# manual was retired by AIPOS-F91); auto = manual /claim still works.
# Default auto; old workspaces without the field are treated as auto (zero error).
# Switching is append-only logged (who / when / why). Judgment stays with the
# Owner — product/advisor only PROPOSE a switch (e.g. on repeated dispatch failures).
# ---------------------------------------------------------------------------

DEFAULT_DISPATCH_MODE = "auto"
_DISPATCH_MODES = ("auto", "manual")


def default_dispatch_mode() -> str:
    return DEFAULT_DISPATCH_MODE


def get_dispatch_mode(project_root: str | Path) -> str:
    """Read dispatch_mode from project.json. Absent/invalid -> 'auto' (back-comat)."""
    project_json = read_project_json(project_root)
    mode = str(project_json.get("dispatch_mode") or "").strip().lower()
    return mode if mode in _DISPATCH_MODES else DEFAULT_DISPATCH_MODE


def dispatch_mode_trail_path(project_root: str | Path) -> Path:
    """Append-only switch trail location: <project_root>/governance/dispatch_mode_log.md."""
    return governance_paths(project_root)["decision_log"].parent / "dispatch_mode_log.md"


def set_dispatch_mode(
    project_root: str | Path,
    mode: str,
    *,
    by: str = "owner",
    reason: str = "",
) -> tuple[str, Path]:
    """Owner-only switch of dispatch_mode. Writes project.json (preserve all fields)
    and appends an append-only trail entry. Returns (new_mode, trail_path).

    Refuses invalid modes. Does not mint tokens or confirm gates (local Owner action,
    like set_global_config_value).
    """
    clean = str(mode or "").strip().lower()
    if clean not in _DISPATCH_MODES:
        raise ValueError(f"dispatch_mode must be one of {list(_DISPATCH_MODES)}, got: {mode!r}")
    root = Path(project_root)
    path = project_json_path(root)
    data = read_project_json(root)
    previous = str(data.get("dispatch_mode") or "").strip().lower() or DEFAULT_DISPATCH_MODE
    if previous not in _DISPATCH_MODES:
        previous = DEFAULT_DISPATCH_MODE
    data["dispatch_mode"] = clean
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    # append-only trail(AIPOS-F140 件③: 首建带声明头, 经唯一写口 governance_add.append_governance_doc_line; 既有文件不动)
    from tools.aipos_cli.governance_add import append_governance_doc_line

    trail = dispatch_mode_trail_path(root)
    ts = iso_z()
    line = f"- {ts}  `{previous}` -> `{clean}`  by={by}  reason={reason or '(none)'}\n"
    append_governance_doc_line(trail, line, title="Dispatch Mode Switch Log (append-only)")
    return clean, trail


def project_root_for(home_root: str | Path, name: str) -> Path:
    """The intended <home>/<name> root for a project (no existence assertion)."""
    return Path(home_root).expanduser().resolve() / str(name).strip()


def project_json_path(project_root: str | Path) -> Path:
    return Path(project_root) / "project.json"


def read_project_json(project_root: str | Path, *, shared: bool = False) -> dict[str, Any]:
    """Read project.json; returns {} if absent. Sole authority for code_repo (ruling 6).
    AIPOS-F229: shared=True = load_workspace_config(shared=True) (read-only callers only, see there)."""
    path = project_json_path(project_root)
    if not path.is_file():
        return {}
    try:
        return load_workspace_config(path, shared=shared)
    except ValueError as exc:  # AIPOS-F332: 可能正撞上 update_project_json 原地改写的半截; 等写者放锁再读一次, 仍坏 = 真坏
        try:
            with open(path, encoding="utf-8") as handle, exclusive_flock(handle, seconds=2):
                return load_workspace_config(path, shared=shared)
        except FileLockBusy:
            raise exc


def declared_project_id(governance_root: str | Path) -> str:
    """AIPOS-F108 件③(H6): 治理根 project.json#project(config.schema project_json.project, required)。
    经唯一读取口 read_project_json; 缺文件/缺键/空值/读失败 = ValueError(DRAFT_PROJECT_UNDECLARED, 带出口), 禁回落写死项目 ID。"""
    root = Path(governance_root)
    try:
        value = read_project_json(root).get("project")
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"DRAFT_PROJECT_UNDECLARED: 治理根 {root} 的 project.json 读取失败({exc})。出口: 修正 project.json 或显式给 project"
        ) from exc
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        raise ValueError(
            f"DRAFT_PROJECT_UNDECLARED: 治理根 {root} 的 project.json 未声明 project(config.schema project_json.project)。"
            "出口: 在 project.json 写 \"project\": \"<项目ID>\", 或草稿显式给 project"
        )
    return text


# ---------------------------------------------------------------------------
# AIPOS-F78 件④: 项目落点声明(project.json paths 段)的唯一读取口。
# 声明表(键名/默认值)在 config.schema.json configuration_sources.project_json.schema.paths 一处;
# 缺段/缺键取 default(=现行路径, 0 迁移)。推导核/loop/ingest/渲染器/骨架写入全部经此函数,
# 禁写死 task_cards/…/RETURN.md 或 5_tasks/records/returns。
# ---------------------------------------------------------------------------

PROJECT_PATH_KEYS = ("return_root", "verdict_root", "queue_root", "task_cards_root", "manual_gate_mode", "finalize_mode",
                     "foundation_backlog", "hard_rules_source", "policies_root",  # AIPOS-F103 件④: 信封目录
                     "authorizations_root",  # AIPOS-F224: 项目常设授权目录(<键>/<authorization_id>/r<修订号>.md; 唯一读取口 autonomy_policy.authorizations_dir)
                     "loop_runs_root",  # AIPOS-F131 件①: loop 运行记录落点
                     "stage_archive_root",  # AIPOS-F145 件①: 阶段档案目录(缺省 = 声明 default_from)
                     "roadmap_file",  # AIPOS-F171 件①: 结构化路线图声明文件(缺省 governance/roadmap.yaml; 唯一读写 roadmap.py)
                     "scratch_root",  # AIPOS-F187 件①: 子 agent 草稿 / 日志目录根(可选; 解析与「不得落治理根」校验唯一 subagent_kickoff.scratch_dir)
                     "validation_helper_root",  # AIPOS-F203 件①: 验证 helper 按 run 固定的快照库(内容寻址; 读写唯一 validation_root)
                     "workstations_root")  # AIPOS-F262 件③: 新接入工位缺省目录根(可选; 缺省模板与校验唯一 onboarding.workstation_dirs)
#: AIPOS-F145 件①: 阶段档案落点键(唯一读取口 stage_archive_root; 阶段闸门拒因出口按此键渲染)
STAGE_ARCHIVE_PATH_KEY = "stage_archive_root"
# AIPOS-F78B 件②: 非路径键(值域读声明 enum), 与布尔 manual_gate_mode 一样不做路径解析
PROJECT_ENUM_KEYS = ("finalize_mode",)


def _project_paths_declaration() -> dict[str, dict[str, Any]]:
    """读 config.schema configuration_sources.project_json.schema.paths.schema(声明缺 = SchemaLoadError, fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (
        load_schema("config")
        .get("configuration_sources", {})
        .get("project_json", {})
        .get("schema", {})
        .get("paths", {})
        .get("schema")
    )
    if not isinstance(decl, dict) or not decl:
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.paths.schema 未声明")
    return decl


def git_dir_of(root: Path) -> Path | None:
    """The git directory holding ``root`` (walk up for .git; a .git file = `gitdir: <path>`); none = None. No subprocess.
    AIPOS-F245: moved here from project_upgrade._git_dir (which now delegates; one implementation)."""
    for base in (root, *root.parents):
        dot = base / ".git"
        if dot.is_dir():
            return dot
        if dot.is_file():
            try:
                text = dot.read_text(encoding="utf-8").strip()
            except OSError:
                return None
            if text.startswith("gitdir:"):
                target = Path(text.split(":", 1)[1].strip())
                return target if target.is_absolute() else (base / target)
            return None
    return None


def project_paths(governance_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F245 件②: 读盘上 project.json(project 未给)时, 请求级只读作用域内(task_loader.read_request_scope)每治理根每请求只解析一次
    (原看板一次总览 3300 次), 每次交出私有副本; 作用域外 / project 给出 = 每次照算。解析见 _project_paths。"""
    if project is not None:
        return _project_paths(governance_root, project=project)
    from tools.aipos_cli.frontmatter import _fresh_copy
    from tools.aipos_cli.task_loader import request_memo

    return _fresh_copy(request_memo(("workspace_config.project_paths", str(Path(governance_root))),
                                    lambda: _project_paths(governance_root)))


def _project_paths(governance_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F78: 解析项目落点声明。返回 {return_root: Path, verdict_root: Path, queue_root: Path,
    task_cards_root: Path, manual_gate_mode: bool, finalize_mode: str, foundation_backlog: Path | None,
    hard_rules_source: Path | None, policies_root: Path, declared: {key: bool}}。

    AIPOS-F89 件② M17: 项目治理文档位(foundation_backlog / hard_rules_source)为可选声明(声明表 optional=true, 无 default):
    未声明 = None, 产品不假设任何治理文档名存在。

    - 相对路径相对治理根; 绝对路径原样。
    - manual_gate_mode: paths 段优先, 兼容顶层 project.json manual_gate_mode(F73C 件①)。
    - project.json 读失败 = 精确捕获 + warning + 视为未声明(不静默吞)。
    - AIPOS-F125: project 给出 = 校验/解析这份(将写入的)内容而非盘上文件(update_project_json 写前预检, 同一读取口)。
    - AIPOS-F145 件①: stage_archive_root(阶段档案目录)无 default 字面量, 缺省经声明 default_from 取
      governance_structure.paths.stage_archive(_declared_default_from); 便捷读取口 stage_archive_root()。
    - AIPOS-F147 件③(gap #115): default_from 另认 ``project_json.paths.<键>``(同段另一键的取值: 项目声明了用声明, 否则用其缺省)——
      task_cards_root 未声明 = 取 return_root(台账根随交回根; lybra 两者同为 task_cards, 行为不变)。
    """
    root = Path(governance_root)
    decl = _project_paths_declaration()
    if project is None:
        try:
            project = read_project_json(root, shared=True)  # AIPOS-F229: read-only here (keys read, values turned into new objects)
        except (OSError, ValueError) as exc:
            import sys

            print(f"Warning: project.json unreadable at {root}, using declared default paths: {exc}", file=sys.stderr)
            project = {}
    raw_paths = project.get("paths") if isinstance(project.get("paths"), dict) else {}
    result: dict[str, Any] = {"declared": {}}
    for key in PROJECT_PATH_KEYS:
        spec = decl.get(key) or {}
        default = _declared_default(key, decl, raw_paths)  # AIPOS-F145 件① / F147 件③: 缺省取既有声明, 不写第二份
        declared = key in raw_paths and raw_paths.get(key) not in (None, "")
        value = raw_paths.get(key) if declared else default
        if key == "manual_gate_mode":
            if not declared and "manual_gate_mode" in project:
                value, declared = project.get("manual_gate_mode"), True
            result[key] = bool(value)
        elif key in PROJECT_ENUM_KEYS:
            allowed = [str(v) for v in (spec.get("enum") or [])]
            text = str(value or "").strip()
            if allowed and text not in allowed:
                raise ValueError(
                    f"project.json paths.{key}={text!r} 不在声明值域 {allowed}(config.schema project_json.paths.{key}.enum)"
                )
            result[key] = text
        else:
            if value in (None, "") and spec.get("optional") is True:
                # AIPOS-F89 件② M17: 可选落点(项目治理文档, 如卡编年史 / 硬规矩来源)未声明 = None, 消费方按声明的缺省行为处理
                result[key] = None
                result["declared"][key] = False
                continue
            if value in (None, ""):
                from tools.schema_loader import SchemaLoadError

                raise SchemaLoadError(f"config.schema.json project_json.paths.{key} 无 default 且 project.json 未声明")
            path = Path(str(value)).expanduser()
            result[key] = path if path.is_absolute() else root / path
        result["declared"][key] = declared
    from tools.aipos_cli.file_layout import apply_to_paths  # AIPOS-F334: 已采用统一目录标准的项目 = 标准值(旧值留给旧卡)

    return apply_to_paths(root, project, result)


#: AIPOS-F147 件③: default_from 指同段另一键(project_json.paths.<键>)的前缀
PROJECT_PATHS_DEFAULT_FROM_PREFIX = "project_json.paths."


def _declared_default(key: str, decl: dict[str, dict[str, Any]], raw_paths: dict[str, Any],
                      _chain: tuple[str, ...] = ()) -> Any:
    """一个 paths 键的缺省值(未声明时取值): 声明 default 字面量; 否则 default_from——
    ``governance_structure.paths.<键>``(AIPOS-F145 件①, _declared_default_from)或 ``project_json.paths.<键>``(AIPOS-F147 件③:
    同段另一键的取值 = 项目声明了用声明值, 否则递归取其缺省)。所指键未声明于本段 / 成环 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError

    spec = decl.get(key) or {}
    default = spec.get("default")
    ref = spec.get("default_from")
    if default not in (None, "") or not ref:
        return default
    text = str(ref).strip()
    if not text.startswith(PROJECT_PATHS_DEFAULT_FROM_PREFIX):
        return _declared_default_from(key, text)
    target = text[len(PROJECT_PATHS_DEFAULT_FROM_PREFIX):]
    if target not in decl or target == key or target in _chain:
        raise SchemaLoadError(f"config.schema.json project_json.paths.{key}.default_from={text!r}: "
                              f"所指键须为本段另一已声明键且不成环(链 {' → '.join(_chain + (key, target))})")
    if target in raw_paths and raw_paths.get(target) not in (None, ""):
        return raw_paths.get(target)
    return _declared_default(target, decl, raw_paths, _chain + (key,))


def _declared_default_from(key: str, ref: Any) -> str:
    """AIPOS-F145 件①: project_json.paths.<key>.default_from 解析(``governance_structure.paths.<键>`` 形)——
    取该键声明的 path(相对治理根, 去首尾 /)。形不合 / 所指键缺 = SchemaLoadError(fail-closed)。
    AIPOS-F147 件③: ``project_json.paths.<键>`` 形由 _declared_default 先行分流, 不进本函数。"""
    from tools.schema_loader import SchemaLoadError, get_governance_path

    prefix = "governance_structure.paths."
    text = str(ref or "").strip()
    if not text.startswith(prefix) or not text[len(prefix):]:
        raise SchemaLoadError(f"config.schema.json project_json.paths.{key}.default_from={text!r} 须为 {prefix}<键>"
                              f" 或 {PROJECT_PATHS_DEFAULT_FROM_PREFIX}<键>")
    rel = str(get_governance_path(text[len(prefix):]).get("path") or "").strip().strip("/")
    if not rel:
        raise SchemaLoadError(f"config.schema.json {text}.path 为空(project_json.paths.{key}.default_from)")
    return rel


def stage_archive_root(governance_root: str | Path) -> Path:
    """AIPOS-F145 件①: 项目阶段档案目录的唯一读取口 = project_paths()[STAGE_ARCHIVE_PATH_KEY]
    (project.json paths.stage_archive_root 声明; 未声明 = 声明 default_from 所指 governance_structure.paths.stage_archive)。
    读写阶段档案的点(阶段闸门 / brief / governance-commit / close 鲜度 / governance add stage / 脚手架)一律经此, 禁直接解析。"""
    return Path(project_paths(governance_root)[STAGE_ARCHIVE_PATH_KEY])


# ---------------------------------------------------------------------------
# AIPOS-F78C 件①②: 仓清单声明(project.json repos 段)与「按卡取仓」的唯一解析函数。
# 声明表在 config.schema.json configuration_sources.project_json.schema.repos 一处(形/拒因码);
# code_repo 降为兼容别名(= repos.items[repos.default]); 卡面 lane.repo(card.schema lane)写仓名或绝对路径。
# 凡「按卡取仓」(worktree 落点/ingest 核 tip/finalize --workspace-root/审计卡产品仓/交回判据/claim 上下文/渲染)
# 一律 resolve_card_repo(); 「项目级」用途(注册/结构校验/看板列全部仓)读 project_repos()。禁第二读法。
# ---------------------------------------------------------------------------

REPOS_DECL_CODES = ("REPOS_CONFLICT", "LANE_REPO_UNDECLARED", "INGEST_REPO_MISMATCH")


class CardRepoUnresolved(ValueError):
    """按卡取仓解析失败(fail-closed)。code ∈ config.schema project_json.schema.repos.reject_codes(+ REPO_PATH_MISSING)。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.reason = message


def _project_repos_declaration() -> dict[str, Any]:
    """读 config.schema configuration_sources.project_json.schema.repos(声明缺 = SchemaLoadError, fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (
        load_schema("config")
        .get("configuration_sources", {})
        .get("project_json", {})
        .get("schema", {})
        .get("repos")
    )
    if not isinstance(decl, dict) or not isinstance(decl.get("schema"), dict) or not decl.get("reject_codes"):
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.repos 未声明")
    return decl


def _same_path(a: Path, b: Path) -> bool:
    a, b = Path(a).expanduser(), Path(b).expanduser()
    if a == b:
        return True
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def project_repos(governance_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F245 件②: 读盘上 project.json(project 未给)时, 请求级只读作用域内每治理根每请求只解析一次(原看板一次总览 3200+ 次, 每卡
    lane 解析各一次), 每次交出私有副本; 作用域外 / project 给出 = 每次照算。解析见 _project_repos。"""
    if project is not None:
        return _project_repos(governance_root, project=project)
    from tools.aipos_cli.frontmatter import _fresh_copy
    from tools.aipos_cli.task_loader import request_memo

    return _fresh_copy(request_memo(("workspace_config.project_repos", str(Path(governance_root))),
                                    lambda: _project_repos(governance_root)))


def _project_repos(governance_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F78C 件①: 解析项目仓清单(唯一读取口)。

    返回 {declared: bool, default: str|None, items: {仓名: Path}, no_deploy: [仓名], no_push: [仓名], code_repo: Path|None, project_json_exists: bool}。
    - AIPOS-F135 件③: repos.no_deploy = 「本仓不部署」仓名列表(缺省 []); 须为 items 内仓名的字符串列表, 否则 REPOS_CONFLICT。
    - AIPOS-F310 件②: repos.no_push = 「本仓只本地合入、不推送」仓名列表(缺省 [], 与 no_deploy 同构); 同样须为 items 内仓名的字符串列表, 否则 REPOS_CONFLICT。
    - repos 段缺 = declared False, items 为空; code_repo 单独给出(单仓项目零感知)。
    - repos 段在: default 必在 items 内, items 值必须是非空绝对路径, code_repo(若写)必须 = items[default],
      否则 CardRepoUnresolved(REPOS_CONFLICT)。project.json 读失败 = OSError/ValueError 原样抛(不吞)。
    - AIPOS-F125: project 给出 = 校验这份(将写入的)内容而非盘上文件(update_project_json 写前预检, 同一读取口)。
    """
    root = Path(governance_root)
    _project_repos_declaration()  # 声明缺 = SchemaLoadError(fail-closed), 代码不写死第二份形
    exists = project_json_path(root).is_file()
    if project is None:
        project = read_project_json(root, shared=True)  # AIPOS-F229: read-only here (keys read, values turned into new objects)
    code_repo_raw = str(project.get("code_repo") or "").strip()
    code_repo = Path(code_repo_raw).expanduser() if code_repo_raw else None
    raw = project.get("repos")
    if raw in (None, {}):
        return {"declared": False, "default": None, "items": {}, "no_deploy": [], "no_push": [], "code_repo": code_repo, "project_json_exists": exists}
    where = f"{project_json_path(root)} repos"
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), dict) or not raw.get("items"):
        raise CardRepoUnresolved("REPOS_CONFLICT", f"{where} 须为 {{default: <仓名>, items: {{<仓名>: <绝对路径>}}}}(config.schema project_json.repos)")
    items: dict[str, Path] = {}
    for name, value in raw["items"].items():
        text = str(value or "").strip()
        if not str(name).strip() or not text or not Path(text).expanduser().is_absolute():
            raise CardRepoUnresolved("REPOS_CONFLICT", f"{where}.items[{name!r}]={value!r} 须为非空绝对路径")
        items[str(name).strip()] = Path(text).expanduser()
    default = str(raw.get("default") or "").strip()
    if default not in items:
        raise CardRepoUnresolved("REPOS_CONFLICT", f"{where}.default={default!r} 不在 items {sorted(items)} 内")
    if code_repo is not None and not _same_path(code_repo, items[default]):
        raise CardRepoUnresolved(
            "REPOS_CONFLICT",
            f"{where}: code_repo={code_repo} ≠ items[{default!r}]={items[default]}(code_repo 是 repos.default 的兼容别名, 须一致或缺省)",
        )
    raw_no_deploy = raw.get("no_deploy", [])
    if not isinstance(raw_no_deploy, list) or any(not isinstance(n, str) or n.strip() not in items for n in raw_no_deploy):
        raise CardRepoUnresolved(
            "REPOS_CONFLICT",
            f"{where}.no_deploy={raw_no_deploy!r} 须为 items {sorted(items)} 内仓名的列表(config.schema project_json.repos.no_deploy)",
        )
    no_deploy = sorted({n.strip() for n in raw_no_deploy})
    # AIPOS-F310 件②: repos.no_push(与 no_deploy 同构: items 内仓名列表, 缺省 [])
    raw_no_push = raw.get("no_push", [])
    if not isinstance(raw_no_push, list) or any(not isinstance(n, str) or n.strip() not in items for n in raw_no_push):
        raise CardRepoUnresolved(
            "REPOS_CONFLICT",
            f"{where}.no_push={raw_no_push!r} 须为 items {sorted(items)} 内仓名的列表(config.schema project_json.repos.no_push)",
        )
    no_push = sorted({n.strip() for n in raw_no_push})
    return {"declared": True, "default": default, "items": items, "no_deploy": no_deploy, "no_push": no_push, "code_repo": code_repo,
            "project_json_exists": exists}


#: AIPOS-F118 件② + AIPOS-F234 件③: test_contract.post_merge_regression 的键(config.schema 声明须恰为此集)
PMR_KEYS = ("mode", "execution", "timeout_seconds", "timeout_recent_runs", "timeout_factor", "serialize")
TEST_CONTRACT_KEYS = ("runall_path", "require_tests", "test_file_globs", "post_merge_regression", "isolation",
                      "ratchet", "residual_processes",  # AIPOS-F187 件①: 开工稿验证 / 交回节引用的项目声明(人读文本 / pgrep 式样)
                      "owner_ref",  # AIPOS-F237 件①: set-test-contract 改写依据(Owner 指示摘要)
                      "scopes", "env_keys")  # AIPOS-F355: 同仓多业务的测试范围 / 影响测试结果的环境变量名
#: AIPOS-F187 件①: test_contract 的非空单行文本键(开工稿引用; 未声明 = None / 声明 default); AIPOS-F237: + owner_ref
TEST_CONTRACT_TEXT_KEYS = ("ratchet", "residual_processes", "owner_ref")


def _post_merge_regression_decl(test_contract_decl: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F118 件②: config.schema test_contract.schema.post_merge_regression 声明(键值域 + 缺省)。声明缺/形坏 = SchemaLoadError。"""
    from tools.schema_loader import SchemaLoadError

    decl = (test_contract_decl.get("schema") or {}).get("post_merge_regression")
    keys = (decl or {}).get("schema") if isinstance(decl, dict) else None
    if not isinstance(keys, dict) or set(keys) != set(PMR_KEYS):
        raise SchemaLoadError(f"config.schema.json test_contract.schema.post_merge_regression.schema 未声明或键不为 {'/'.join(PMR_KEYS)}")
    for key in ("mode", "execution"):
        values = keys[key].get("values")
        if not isinstance(values, list) or keys[key].get("default") not in values:
            raise SchemaLoadError(f"config.schema.json post_merge_regression.{key} 的 values/default 未声明或 default 不在 values 内")
    default_timeout = keys["timeout_seconds"].get("default")
    if not isinstance(default_timeout, int) or isinstance(default_timeout, bool) or default_timeout < 1:
        raise SchemaLoadError("config.schema.json post_merge_regression.timeout_seconds.default 未声明或非正整数")
    # AIPOS-F234 件③: 时限推导 / 排队键的缺省(缺省 = 行为不变)
    runs, factor, serialize = (keys[k].get("default") for k in ("timeout_recent_runs", "timeout_factor", "serialize"))
    if (not isinstance(runs, int) or isinstance(runs, bool) or runs < 0 or not isinstance(factor, (int, float)) or isinstance(factor, bool)
            or factor < 1 or not isinstance(serialize, bool)):
        raise SchemaLoadError("config.schema.json post_merge_regression.timeout_recent_runs(≥0 整数)/ timeout_factor(≥1 数)/ serialize(布尔)缺省未声明或形坏")
    return keys


def _isolation_decl(test_contract_decl: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F126 件②: config.schema test_contract.schema.isolation 声明(mode / network 值域 + 缺省)。声明缺/形坏 = SchemaLoadError。"""
    from tools.schema_loader import SchemaLoadError

    decl = (test_contract_decl.get("schema") or {}).get("isolation")
    keys = (decl or {}).get("schema") if isinstance(decl, dict) else None
    if not isinstance(keys, dict) or set(keys) != {"mode", "network"}:
        raise SchemaLoadError("config.schema.json test_contract.schema.isolation.schema 未声明或键不为 mode/network")
    for key in ("mode", "network"):
        values = keys[key].get("values") if isinstance(keys[key], dict) else None
        if not isinstance(values, list) or keys[key].get("default") not in values:
            raise SchemaLoadError(f"config.schema.json test_contract.isolation.{key} 的 values/default 未声明或 default 不在 values 内")
    return keys


def isolation_defaults(test_contract_decl: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F126 件②: 隔离声明缺省 {mode, network, source}(各键取 config.schema default)。"""
    keys = _isolation_decl(test_contract_decl)
    return {"mode": keys["mode"]["default"], "network": keys["network"]["default"], "source": "config.schema test_contract.isolation 缺省"}


def apply_isolation_override(current: dict[str, Any], raw: Any, label: str) -> dict[str, Any]:
    """AIPOS-F126 件②: 单次覆盖(run-all 执行器 --isolation)走同一校验; 来源记「<label> 单次覆盖」。值不在声明值域 = ValueError(TEST_CONTRACT_INVALID)。"""
    from tools.schema_loader import load_schema

    decl = load_schema("config").get("configuration_sources", {}).get("project_json", {}).get("schema", {}).get("test_contract") or {}
    return {**_apply_isolation(current, _isolation_decl(decl), raw, label), "source": f"{label} 单次覆盖"}


def _apply_isolation(current: dict[str, Any], keys: dict[str, Any], raw: Any, label: str) -> dict[str, Any]:
    """AIPOS-F126 件②: 项目声明逐键覆盖 current。形不合声明 = ValueError(TEST_CONTRACT_INVALID)。"""
    if not isinstance(raw, dict):
        raise ValueError(f"TEST_CONTRACT_INVALID: {label}.isolation 须为对象(config.schema test_contract.isolation)")
    unknown = sorted(set(raw) - set(keys))
    if unknown:
        raise ValueError(f"TEST_CONTRACT_INVALID: {label}.isolation 含未声明键 {unknown}(允许 {sorted(keys)})")
    resolved = dict(current)
    for key in ("mode", "network"):
        if key in raw:
            if raw[key] not in keys[key]["values"]:
                raise ValueError(f"TEST_CONTRACT_INVALID: {label}.isolation.{key}={raw[key]!r} 不在声明值域 {keys[key]['values']}")
            resolved[key] = raw[key]
    resolved["source"] = f"{label}.isolation"
    return resolved


def _apply_post_merge_regression(current: dict[str, Any], keys: dict[str, Any], raw: Any, label: str) -> dict[str, Any]:
    """AIPOS-F118 件②: 项目声明逐键覆盖 current(缺省或上层已解析值)。形不合声明 = ValueError(TEST_CONTRACT_INVALID)。"""
    if not isinstance(raw, dict):
        raise ValueError(f"TEST_CONTRACT_INVALID: {label}.post_merge_regression 须为对象(config.schema test_contract.post_merge_regression)")
    unknown = sorted(set(raw) - set(keys))
    if unknown:
        raise ValueError(f"TEST_CONTRACT_INVALID: {label}.post_merge_regression 含未声明键 {unknown}(允许 {sorted(keys)})")
    resolved = dict(current)
    for key in ("mode", "execution"):
        if key in raw:
            if raw[key] not in keys[key]["values"]:
                raise ValueError(f"TEST_CONTRACT_INVALID: {label}.post_merge_regression.{key}={raw[key]!r} 不在声明值域 {keys[key]['values']}")
            resolved[key] = raw[key]
    if "timeout_seconds" in raw:
        value = raw["timeout_seconds"]
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"TEST_CONTRACT_INVALID: {label}.post_merge_regression.timeout_seconds={value!r} 须为正整数(秒)")
        resolved["timeout_seconds"] = value
    # AIPOS-F234 件③: 时限推导(近 N 次实测中位数 × 倍数, 声明值为下限)与并发排队
    if "timeout_recent_runs" in raw:
        value = raw["timeout_recent_runs"]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"TEST_CONTRACT_INVALID: {label}.post_merge_regression.timeout_recent_runs={value!r} 须为 ≥0 整数(0 = 不推导)")
        resolved["timeout_recent_runs"] = value
    if "timeout_factor" in raw:
        value = raw["timeout_factor"]
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 1:
            raise ValueError(f"TEST_CONTRACT_INVALID: {label}.post_merge_regression.timeout_factor={value!r} 须为 ≥1 的数")
        resolved["timeout_factor"] = value
    if "serialize" in raw:
        if not isinstance(raw["serialize"], bool):
            raise ValueError(f"TEST_CONTRACT_INVALID: {label}.post_merge_regression.serialize={raw['serialize']!r} 须为 true/false")
        resolved["serialize"] = raw["serialize"]
    if resolved["mode"] == "block" and resolved["execution"] == "async":
        raise ValueError(
            f"TEST_CONTRACT_INVALID: {label}.post_merge_regression mode=block 不可配 execution=async"
            "(异步结果出来时部署已发生, 无从撤销合并); block 须 sync, 或改 mode=warn"
        )
    resolved["source"] = f"{label}.post_merge_regression"
    return resolved


def project_test_contract(governance_root: str | Path, repo_path: str | Path | None = None, *,
                          project: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F93 件③: 交回检查测试约定的唯一读取口(声明 config.schema project_json.schema.test_contract)。

    返回 {runall_path: str|None, require_tests: bool|None, test_file_globs: list[str], test_file_globs_source: str, source: str}:
    顶层声明, 卡仓(repo_path, 调用方已按卡解析)在 repos.items 内且 test_contract.repos 有该仓覆盖时逐键覆盖。
    runall_path / require_tests 未声明 = None(调用方跳过该判据并 warning)。
    AIPOS-F97 件②: test_file_globs 未声明 = schema 声明的缺省(test_contract.schema.test_file_globs.default; 缺/形坏 = SchemaLoadError,
    代码不写死式样), 项目声明 = 整体替换。
    AIPOS-F118 件②: post_merge_regression = {mode, execution, timeout_seconds, source}(finalize 合并后回归策略; 未声明键取
    config.schema 各键 default, 顶层与 repos 覆盖逐键覆盖)。
    AIPOS-F126 件②: isolation = {mode, network, source}(run-all 执行器事前隔离声明; 同上逐键覆盖)。
    形不合声明 = ValueError("TEST_CONTRACT_INVALID: …")(fail-closed, 调用方拒并给出口); project.json 读失败原样抛。
    AIPOS-F237 件①: project 给出 = 校验这份(将写入的)内容而非盘上文件(update_project_json 写前预检, 同一读取口; 同 project_repos)。
    """
    from tools.schema_loader import SchemaLoadError, load_schema

    root = Path(governance_root)
    decl = (
        load_schema("config").get("configuration_sources", {}).get("project_json", {}).get("schema", {}).get("test_contract")
    )
    if not isinstance(decl, dict) or not isinstance(decl.get("schema"), dict):
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.test_contract 未声明")
    globs_decl = decl["schema"].get("test_file_globs")
    default_globs = globs_decl.get("default") if isinstance(globs_decl, dict) else None
    if _glob_list_problem(default_globs) is not None:
        raise SchemaLoadError(
            "config.schema.json configuration_sources.project_json.schema.test_contract.schema.test_file_globs.default "
            f"未声明或形坏({_glob_list_problem(default_globs)}); 「测试文件」式样无缺省不可判"
        )
    where = f"{project_json_path(root)} test_contract"
    raw = (project if project is not None else read_project_json(root)).get("test_contract")
    pmr_keys = _post_merge_regression_decl(decl)
    isolation_keys = _isolation_decl(decl)
    result: dict[str, Any] = {
        "runall_path": None,
        "require_tests": None,
        "test_file_globs": list(default_globs),
        "test_file_globs_source": "config.schema test_contract.test_file_globs.default",
        "post_merge_regression": {
            **{key: pmr_keys[key]["default"] for key in PMR_KEYS},
            "source": "config.schema test_contract.post_merge_regression 缺省",
        },
        "isolation": isolation_defaults(decl),
        **_test_contract_text_defaults(decl),
        "scopes": {},
        "env_keys": [],
        "source": f"{where}(未声明)",
    }
    if raw in (None, {}):
        return result
    if not isinstance(raw, dict):
        raise ValueError(f"TEST_CONTRACT_INVALID: {where} 须为对象(config.schema project_json.test_contract)")

    def _apply(spec: dict[str, Any], label: str) -> None:
        unknown = sorted(set(spec) - set(TEST_CONTRACT_KEYS) - ({"repos"} if label == where else set()))
        if unknown:
            raise ValueError(f"TEST_CONTRACT_INVALID: {label} 含未声明键 {unknown}(允许 {list(TEST_CONTRACT_KEYS)})")
        if "runall_path" in spec:
            text = str(spec.get("runall_path") or "").strip()
            if not text or Path(text).is_absolute() or ".." in Path(text).parts:
                raise ValueError(f"TEST_CONTRACT_INVALID: {label}.runall_path={spec.get('runall_path')!r} 须为相对产品仓根的非空路径")
            result["runall_path"] = text
        if "require_tests" in spec:
            if not isinstance(spec.get("require_tests"), bool):
                raise ValueError(f"TEST_CONTRACT_INVALID: {label}.require_tests={spec.get('require_tests')!r} 须为 true/false")
            result["require_tests"] = spec["require_tests"]
        if "test_file_globs" in spec:
            problem = _glob_list_problem(spec.get("test_file_globs"))
            if problem is not None:
                raise ValueError(f"TEST_CONTRACT_INVALID: {label}.test_file_globs={spec.get('test_file_globs')!r} {problem}")
            result["test_file_globs"] = list(spec["test_file_globs"])
            result["test_file_globs_source"] = f"{label}.test_file_globs"
        if "post_merge_regression" in spec:
            result["post_merge_regression"] = _apply_post_merge_regression(
                result["post_merge_regression"], pmr_keys, spec["post_merge_regression"], label
            )
        if "isolation" in spec:
            result["isolation"] = _apply_isolation(result["isolation"], isolation_keys, spec["isolation"], label)
        for key in TEST_CONTRACT_TEXT_KEYS:  # AIPOS-F187 件①: 非空单行文本
            if key in spec:
                text = spec.get(key)
                if not isinstance(text, str) or not text.strip() or "\n" in text:
                    raise ValueError(f"TEST_CONTRACT_INVALID: {label}.{key}={text!r} 须为非空单行字符串")
                result[key] = text.strip()
                result[f"{key}_source"] = f"{label}.{key}"
        if "scopes" in spec:
            result["scopes"] = _test_scopes(spec["scopes"], f"{label}.scopes")
        if "env_keys" in spec:
            names = spec["env_keys"]
            if not isinstance(names, list) or any(not isinstance(n, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n) for n in names):
                raise ValueError(f"TEST_CONTRACT_INVALID: {label}.env_keys={names!r} 须为环境变量名列表")
            result["env_keys"] = list(names)
        entries = [e["runall_path"] for e in test_entries(result)]
        if len(set(entries)) != len(entries):  # 同一入口分不清是谁的结果
            raise ValueError(f"TEST_CONTRACT_INVALID: {label} 每个业务(和全仓)的测试入口须各不相同, 实为 {entries}")
        result["source"] = label

    _apply(raw, where)
    overrides = raw.get("repos")
    if overrides in (None, {}):
        return result
    if not isinstance(overrides, dict):
        raise ValueError(f"TEST_CONTRACT_INVALID: {where}.repos 须为 {{仓名: {{…}}}}")
    repos = project_repos(root, project=project)
    for name, spec in overrides.items():
        if name not in repos["items"]:
            raise ValueError(f"TEST_CONTRACT_INVALID: {where}.repos 键 {name!r} 不在 project.json repos.items {sorted(repos['items'])} 内")
        if not isinstance(spec, dict):
            raise ValueError(f"TEST_CONTRACT_INVALID: {where}.repos[{name!r}] 须为对象")
        if repo_path is not None and _same_path(Path(repo_path), repos["items"][name]):
            _apply(spec, f"{where}.repos[{name!r}]")
    return result


def _test_scopes(raw: Any, label: str) -> dict[str, dict[str, Any]]:
    """AIPOS-F355: test_contract.scopes 的形校验与归一: {业务名: {runall_path, paths}}(路径相对仓根; 同一目录写进几个业务 = 公共目录)。"""
    if not isinstance(raw, dict):
        raise ValueError(f"TEST_CONTRACT_INVALID: {label} 须为 {{业务名: {{runall_path, paths}}}}")
    out: dict[str, dict[str, Any]] = {}
    for name, spec in raw.items():
        paths = spec.get("paths") if isinstance(spec, dict) else None
        if not re.fullmatch(r"[^\s=:,;/]+", str(name)) or not isinstance(spec, dict) or set(spec) != {"runall_path", "paths"} or not isinstance(paths, list) or not paths:
            raise ValueError(f"TEST_CONTRACT_INVALID: {label}[{name!r}] 须为 {{runall_path, paths: [目录, …]}}, 业务名不含空格和 = : , ; /")
        clean = []
        for item in [spec["runall_path"], *paths]:
            parts = Path(str(item).strip()).parts if isinstance(item, str) else ()
            if not parts or Path(item).is_absolute() or ".." in parts:
                raise ValueError(f"TEST_CONTRACT_INVALID: {label}[{name!r}] 的 {item!r} 须为相对产品仓根的非空路径")
            clean.append("/".join(parts))
        out[str(name)] = {"runall_path": clean[0], "paths": list(dict.fromkeys(clean[1:]))}
    return out


def test_entries(contract: dict[str, Any]) -> list[dict[str, Any]]:
    """AIPOS-F355: 声明的测试入口 [{scope(None = 全仓), runall_path, paths}](全仓在前; 没有声明 = 空)。"""
    whole = [{"scope": None, "runall_path": contract["runall_path"], "paths": []}] if contract.get("runall_path") else []
    return whole + [{"scope": name, **spec} for name, spec in (contract.get("scopes") or {}).items()]


test_entries.__test__ = False  # 名字以 test 开头, 防 pytest 当用例收集


def _test_contract_text_defaults(test_contract_decl: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F187 件①: test_contract 文本键(TEST_CONTRACT_TEXT_KEYS)的缺省 = 声明 default(无 default = None)与来源说明。
    声明缺键 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError

    out: dict[str, Any] = {}
    for key in TEST_CONTRACT_TEXT_KEYS:
        spec = (test_contract_decl.get("schema") or {}).get(key)
        if not isinstance(spec, dict):
            raise SchemaLoadError(f"config.schema.json project_json.test_contract.schema.{key} 未声明")
        default = spec.get("default")
        out[key] = str(default) if isinstance(default, str) and default.strip() else None
        out[f"{key}_source"] = f"config.schema test_contract.{key}.default" if out[key] else f"config.schema test_contract.{key}(未声明)"
    return out


def _glob_list_problem(value: Any) -> str | None:
    """test_file_globs 形校验(声明缺省与项目声明同一规则): 非空列表, 每项非空字符串且不含 /(按文件名匹配)。合规 = None。"""
    if not isinstance(value, list) or not value:
        return "须为非空列表(文件名 glob)"
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return f"项 {item!r} 须为非空字符串"
        if "/" in item:
            return f"项 {item!r} 含 /(式样按文件名匹配, 不含目录)"
    return None


# ---------------------------------------------------------------------------
# AIPOS-F237 件①: `lybra project set-test-contract` —— test_contract.post_merge_regression 的写入口(F234 推导键此前只能手改)。
# 唯一写路径 update_project_json; 校验 = 唯一读取口 project_test_contract(写前预检 + 写后复核); 旗标登记 verbs.schema
# two_phase_protocol.project_json_writers.test_contract(键须恰为 PMR_KEYS, 形只在 config.schema 声明)。
# ---------------------------------------------------------------------------

class TestContractDeclarationError(ValueError):
    """set-test-contract 拒(fail-closed, project.json 不动)。code ∈ verbs.schema project_json_writers.test_contract.reject_codes。"""

    __test__ = False  # 名字以 Test 开头, 防 pytest 当测试类收集

    def __init__(self, code: str, problems: list[str]):
        super().__init__(f"{code}: " + "; ".join(problems))
        self.code = code
        self.problems = list(problems)


_TEST_CONTRACT_REJECT_CODES = ("TEST_CONTRACT_OWNER_REF_REQUIRED", "TEST_CONTRACT_NOTHING_TO_SET", "TEST_CONTRACT_INVALID")


def test_contract_writer_declaration() -> dict[str, Any]:
    """verbs.schema two_phase_protocol.project_json_writers.test_contract(keys {post_merge_regression 键: --旗标} 恰为 PMR_KEYS /
    negated_flags / reject_codes / derivation_line / derivation_labels)。缺 / 形不合 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = ((load_schema("verbs").get("two_phase_protocol") or {}).get("project_json_writers") or {}).get("test_contract")
    keys = decl.get("keys") if isinstance(decl, dict) else None
    negated = decl.get("negated_flags") if isinstance(decl, dict) else None
    codes = decl.get("reject_codes") if isinstance(decl, dict) else None
    labels = decl.get("derivation_labels") if isinstance(decl, dict) else None
    if (not isinstance(keys, dict) or set(keys) != set(PMR_KEYS)
            or not all(isinstance(v, str) and v.startswith("--") for v in keys.values())
            or not isinstance(negated, dict) or not all(k in keys and isinstance(v, str) and v.startswith("--") for k, v in negated.items())
            or not isinstance(codes, dict) or not all(isinstance(codes.get(k), str) and codes[k] for k in _TEST_CONTRACT_REJECT_CODES)
            or not all(f"{{{k}}}" in str(decl.get("derivation_line") or "") for k in ("when", "basis"))
            or not isinstance(labels, dict) or not all(isinstance(labels.get(k), str) and labels[k] for k in ("before", "after"))):
        raise SchemaLoadError("verbs.schema.json two_phase_protocol.project_json_writers.test_contract(keys 恰为 "
                              f"{'/'.join(PMR_KEYS)} → --旗标 / negated_flags / reject_codes {list(_TEST_CONTRACT_REJECT_CODES)} / "
                              "derivation_line 含 {when} {basis} / derivation_labels {before, after})未声明齐")
    return decl


def set_project_test_contract(
    project_root: str | Path,
    values: dict[str, Any],
    *,
    owner_ref: str,
    dry_run: bool = True,
    repo: str | None = None,
    runall_path: str | None = None,
    scopes: list[str] | None = None,
    remove_scopes: list[str] | None = None,
    env_keys: list[str] | None = None,
) -> dict[str, Any]:
    """AIPOS-F355: repo 给出 = 写 test_contract.repos[<仓>](测试入口、业务范围、时限键都按仓); 不给 = 写顶层(多仓项目声明入口 / 范围时须给)。
    runall_path / scopes(<业务>=<入口>:<目录>,…)/ remove_scopes / env_keys: 只写给出的; 写前核对入口文件与目录在该仓基线分支上存在。
    AIPOS-F237 件①: `lybra project set-test-contract` 的唯一实现——写 project.json test_contract.post_merge_regression 中给出的键
    (values: PMR_KEYS 子集, 值 None = 未给; 其余键与 test_contract 其他键原样保留)+ test_contract.owner_ref。
    拒: owner_ref 空 = TEST_CONTRACT_OWNER_REF_REQUIRED; 一个键都没给 = TEST_CONTRACT_NOTHING_TO_SET; 将写内容不合声明 =
    TEST_CONTRACT_INVALID(project_test_contract 写前预检同判; 现有声明本就不合 = 同码, 先修声明)。dry_run(缺省)= 只预演零写入。
    返回 {project_json, dry_run, changed, written, diff, post_merge_regression(写后解析值), owner_ref, before, after}——
    before / after = 单次全量时限推导(post_merge_regression.full_run_timeout 唯一推导)写前 / 写后的 {timeout_seconds, declared, basis}。"""
    import copy

    from tools.aipos_cli.post_merge_regression import full_run_timeout

    test_contract_writer_declaration()  # 声明缺 = SchemaLoadError(fail-closed)
    ref = str(owner_ref or "").strip()
    if not ref or "\n" in ref or "\r" in ref:
        raise TestContractDeclarationError("TEST_CONTRACT_OWNER_REF_REQUIRED", [f"--owner-ref 须为非空单行串, 得到 {owner_ref!r}"])
    given = {k: v for k, v in (values or {}).items() if v is not None}
    unknown = sorted(set(given) - set(PMR_KEYS))
    if unknown:
        raise TestContractDeclarationError("TEST_CONTRACT_INVALID", [f"未声明键 {unknown}(允许 {list(PMR_KEYS)})"])
    layout = {k: v for k, v in (("runall_path", runall_path), ("scopes", scopes), ("remove_scopes", remove_scopes), ("env_keys", env_keys)) if v}
    if not given and not layout:
        raise TestContractDeclarationError("TEST_CONTRACT_NOTHING_TO_SET", ["没有给出任何 post_merge_regression 键、测试入口或业务范围"])
    before_project = read_project_json(project_root)
    repo_name, repo_path = _test_contract_repo(project_root, before_project, repo, needed=bool(layout))
    try:
        before = full_run_timeout(Path(project_root), repo_path, project=before_project)
    except ValueError as exc:  # 现有声明不合 = 拒(先修声明), 不在坏声明上叠写
        raise TestContractDeclarationError("TEST_CONTRACT_INVALID", [f"现有声明不合: {exc}"]) from exc
    staged: dict[str, Any] = {}

    def _mutate(data: dict[str, Any]) -> None:
        section = data.get("test_contract")
        if section is None:
            section = {}
        if not isinstance(section, dict):
            raise TestContractDeclarationError("TEST_CONTRACT_INVALID", [f"test_contract={section!r} 须为对象"])
        whole = section = dict(section)
        if repo_name is not None:
            whole["repos"] = {**(whole.get("repos") or {})}
            section = whole["repos"][repo_name] = dict(whole["repos"].get(repo_name) or {})
        pmr = section.get("post_merge_regression")
        if pmr is None:
            pmr = {}
        if not isinstance(pmr, dict):
            raise TestContractDeclarationError("TEST_CONTRACT_INVALID", [f"test_contract.post_merge_regression={pmr!r} 须为对象"])
        if given:
            section["post_merge_regression"] = {**pmr, **given}
        _apply_test_layout(section, layout, before["contract"]["scopes"])
        section["owner_ref"] = ref
        data["test_contract"] = whole
        staged["after"] = copy.deepcopy(data)

    def _verify(root: Path, *, project: dict[str, Any] | None = None) -> None:
        try:
            project_test_contract(root, project=project)
        except ValueError as exc:
            raise TestContractDeclarationError("TEST_CONTRACT_INVALID", [str(exc)]) from exc

    try:
        planned = copy.deepcopy(before_project)
        _mutate(planned)
        contract = full_run_timeout(Path(project_root), repo_path, project=planned)["contract"]
    except ValueError as exc:
        raise exc if isinstance(exc, TestContractDeclarationError) else TestContractDeclarationError("TEST_CONTRACT_INVALID", [str(exc)]) from exc
    layout_lines = _test_layout_lines(before["contract"], contract, repo_name, repo_path) if layout else []
    outcome = update_project_json(project_root, _mutate, verify=_verify, dry_run=dry_run)
    after = full_run_timeout(Path(project_root), repo_path, project=staged["after"])
    return {**outcome, "project_json": str(project_json_path(project_root)),
            "post_merge_regression": {k: after["post_merge_regression"][k] for k in PMR_KEYS}, "owner_ref": ref,
            "given": given, "repo": repo_name, "layout_lines": layout_lines, "runall_path": after["contract"]["runall_path"],
            "scopes": after["contract"]["scopes"], "env_keys": after["contract"]["env_keys"], "before": {k: before[k] for k in ("timeout_seconds", "declared", "basis")},
            "after": {k: after[k] for k in ("timeout_seconds", "declared", "basis")}}


def _test_contract_repo(project_root: str | Path, project: dict[str, Any], repo: str | None, *, needed: bool) -> tuple[str | None, Path | None]:
    """AIPOS-F355: 声明写到哪个仓: (仓名 | None = 写顶层, 仓路径)。仓名未登记 / 多仓却没说哪个 = 拒, 说明怎么改。"""
    from tools.aipos_cli.evidence_reuse import text

    repos = project_repos(project_root, project=project)
    items, known = repos["items"] if repos["declared"] else {}, ", ".join(sorted(repos["items"] if repos["declared"] else {})) or "-"
    if repo:
        if repo not in items:
            raise TestContractDeclarationError("TEST_CONTRACT_INVALID", [text("contract.repo_unknown", repo=repo, known=known)])
        return repo, Path(items[repo])
    if not needed:
        return None, None
    if len(items) > 1:
        raise TestContractDeclarationError("TEST_CONTRACT_INVALID", [text("contract.repo_required", known=known)])
    if set(items) & set((project.get("test_contract") or {}).get("repos") or {}):  # 已按仓声明过 = 继续写在那里, 写顶层会被它盖住
        return _test_contract_repo(project_root, project, next(iter(items)), needed=True)
    path = next(iter(items.values()), None) or repos["code_repo"]
    return None, Path(path) if path else None


def _apply_test_layout(section: dict[str, Any], layout: dict[str, Any], current: dict[str, Any]) -> None:
    """AIPOS-F355: 把测试入口 / 业务范围 / 环境变量名写进声明段(只动给出的; 同名业务整条替换)。"""
    from tools.aipos_cli.evidence_reuse import text

    if "runall_path" in layout:
        section["runall_path"] = str(layout["runall_path"]).strip()
    if "env_keys" in layout:
        section["env_keys"] = list(dict.fromkeys(layout["env_keys"]))
    if "scopes" not in layout and "remove_scopes" not in layout:
        return
    scopes = {name: dict(spec) for name, spec in current.items()}
    for name in layout.get("remove_scopes") or []:
        if scopes.pop(name, None) is None:
            raise TestContractDeclarationError("TEST_CONTRACT_INVALID", [text("contract.scope_unknown", scope=name, known=", ".join(current) or "-")])
    for value in layout.get("scopes") or []:
        found = re.fullmatch(r"\s*([^\s=:,;/]+)=([^:,]+):(.+)", value)
        if not found:
            raise TestContractDeclarationError("TEST_CONTRACT_INVALID", [text("contract.scope_form", value=value)])
        scopes[found[1]] = {"runall_path": found[2].strip(), "paths": [p.strip() for p in found[3].split(",") if p.strip()]}
    section["scopes"] = scopes


def _test_layout_lines(before: dict[str, Any], after: dict[str, Any], repo_name: str | None, repo_path: Path | None) -> list[str]:
    """AIPOS-F355: 核对声明的入口文件与目录在该仓基线分支上存在(不存在 = 拒), 返回逐项「改前 → 改后」与公共目录 / 全仓说明。"""
    import subprocess

    from tools.aipos_cli.evidence_reuse import text
    from tools.aipos_cli.next_resolver import card_base_branch

    ref, repo = card_base_branch(), repo_name or (repo_path.name if repo_path else "-")

    def kind(path: str) -> str:
        done = subprocess.run(["git", "-C", str(repo_path), "cat-file", "-t", f"{ref}:{path}"], capture_output=True, text=True)
        return done.stdout.strip()

    probe = subprocess.run(["git", "-C", str(repo_path), "rev-parse", "--verify", ref], capture_output=True, text=True) if repo_path and repo_path.is_dir() else None
    if probe is None or probe.returncode != 0:
        raise TestContractDeclarationError("TEST_CONTRACT_INVALID", [text("contract.ref_unreadable", repo=repo, ref=ref, detail=(probe.stderr.strip() if probe else str(repo_path)))])
    problems = []
    for entry in test_entries(after):
        if kind(entry["runall_path"]) != "blob":
            problems.append(text("contract.runall_missing", repo=repo, ref=ref, runall=entry["runall_path"]))
        problems += [text("contract.path_missing", repo=repo, ref=ref, path=path, scope=entry["scope"]) for path in entry["paths"] if not kind(path)]
    if problems:
        raise TestContractDeclarationError("TEST_CONTRACT_INVALID", problems)
    prefix = f"test_contract.repos.{repo_name}" if repo_name else "test_contract"

    def flat(contract: dict[str, Any]) -> dict[str, str]:
        shown = {e["scope"]: f"{e['runall_path']}: {', '.join(e['paths'])}" if e["paths"] else e["runall_path"] for e in test_entries(contract)}
        out = {"runall_path" if scope is None else f"scopes.{scope}": value for scope, value in shown.items()}
        return {**out, **({"env_keys": ", ".join(contract["env_keys"])} if contract["env_keys"] else {})}

    old, new = flat(before), flat(after)
    absent = text("contract.absent")
    lines = [text("contract.line", path=f"{prefix}.{key}", before=old.get(key, absent), after=new.get(key, absent)) for key in dict.fromkeys([*old, *new])]
    users: dict[str, list[str]] = {}
    for name, spec in after["scopes"].items():
        for path in spec["paths"]:
            users.setdefault(path, []).append(name)
    lines += [text("contract.shared", path=path, scopes=", ".join(names)) for path, names in users.items() if len(names) > 1]
    if after["scopes"]:
        lines.append(text("contract.whole", runall=after["runall_path"] or text("contract.whole_all")))
    return lines


# git diff --name-status 状态字母: 改动后文件仍在卡分支上(A 新增 / M 修改 / R 重命名·取新路径 / C 复制·取新路径 / T 类型变更)
# 与删除(D)。其余字母(U 未合并 / X 未知 / B 损坏配对)在提交间 diff 中不应出现 = 判不了, fail-closed。
_CHANGE_EXISTS_STATUSES = frozenset("AMRCT")
_CHANGE_DELETED_STATUSES = frozenset("D")


def card_test_files(changes: list[tuple[str, str]], contract: dict[str, Any]) -> list[str]:
    """AIPOS-F97 件①: 「本卡测试文件」唯一判据(交回检查 TEST_NOT_IN_RUNALL 与 NO_TESTS 共用, 禁第二实现)。

    changes = 卡分支改动集 [(状态字母, 改动后路径)](board_adapter._card_branch_changed_files(with_status=True), 即
    `git diff --name-status main...card/<ID>`; 重命名/复制已取新路径)。contract = project_test_contract 的返回。
    规则: 删除项(D)排除——删除的文件无法登记, 也不是「本卡测试改动」; 仍存在的文件(A/M/R/C/T)经 is_test_file(文件名
    fnmatchcase 命中 contract["test_file_globs"] 任一式样, 且不是测试清单 runall_path 本身)= 测试文件。保持输入顺序。
    未识别状态 / 式样缺 = ValueError("TEST_FILES_UNRESOLVED: …")(fail-closed, 调用方拒并给出口)。"""
    is_test_file("", contract)  # 式样缺/形坏先拒(空改动集也不放过形坏约定)
    result: list[str] = []
    for status, path in changes:
        letter = str(status or "")[:1]
        if letter in _CHANGE_DELETED_STATUSES:
            continue
        if letter not in _CHANGE_EXISTS_STATUSES:
            raise ValueError(
                f"TEST_FILES_UNRESOLVED: 改动集状态 {status!r}({path}) 不在可判集合 "
                f"{sorted(_CHANGE_EXISTS_STATUSES | _CHANGE_DELETED_STATUSES)} 内"
            )
        if is_test_file(path, contract):
            result.append(path)
    return result


def is_test_file(path: str, contract: dict[str, Any]) -> bool:
    """AIPOS-F109 件④: 「是测试文件」唯一判定(card_test_files 与 run-all 自动发现 discover_test_files 共用, 同一声明
    test_contract.test_file_globs): 文件名(路径最后一段) fnmatchcase 命中任一式样, 且不是测试清单 runall_path 本身。
    式样缺/形坏 = ValueError("TEST_FILES_UNRESOLVED: …")。"""
    import fnmatch

    globs = contract.get("test_file_globs") if isinstance(contract, dict) else None
    problem = _glob_list_problem(globs)
    if problem is not None:
        raise ValueError(f"TEST_FILES_UNRESOLVED: 测试约定缺 test_file_globs({problem}); 须经 workspace_config.project_test_contract 取约定")
    if path in {entry["runall_path"] for entry in test_entries(contract)}:
        return False
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in globs)


def discover_test_files(paths: list[str], contract: dict[str, Any]) -> list[str]:
    """AIPOS-F109 件④: run-all 自动发现——产品仓文件清单(相对路径)中「是测试文件」者(is_test_file), 去重、按路径排序。
    声明式样即登记: 命中 test_file_globs 的文件不需在清单里逐个登记(并行卡各加测试不再改同一文件 → 合并零冲突, gap #40)。"""
    return sorted({path for path in paths if is_test_file(path, contract)})


def default_test_contract() -> dict[str, Any]:
    """AIPOS-F109 件④: 不依赖任何治理根的测试约定 = config.schema test_contract 缺省(test_file_globs.default)。
    run-all 在产品仓内自运行(审计工作树/他机)时取此; 项目 project.json 覆盖式样时由调用方给出 project_test_contract。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (load_schema("config").get("configuration_sources", {}).get("project_json", {}).get("schema", {}).get("test_contract")) or {}
    globs = ((decl.get("schema") or {}).get("test_file_globs") or {}).get("default")
    if _glob_list_problem(globs) is not None:
        raise SchemaLoadError("config.schema.json test_contract.schema.test_file_globs.default 未声明或形坏; 「测试文件」式样无缺省不可判")
    return {
        "runall_path": None,
        "require_tests": None,
        "test_file_globs": list(globs),
        "test_file_globs_source": "config.schema test_contract.test_file_globs.default",
        "isolation": isolation_defaults(decl),
        "source": "config.schema test_contract(缺省)",
    }


def runall_unregistered(test_files: list[str], runall_text: str) -> tuple[list[str], dict[str, Any]]:
    """AIPOS-F109 件④: 「测试文件已登记进测试清单」唯一判据(门交回检查 TEST_NOT_IN_RUNALL 与各夹具自检共用, 禁第二实现)。

    test_files = 已按 is_test_file 判定的测试文件(相对产品仓根)。清单声明 discover(runall_directives)= 命中声明式样即登记,
    只有文件级 exclude 的算未登记; 无 discover = 原判据(完整路径或文件名出现在清单文本中)。
    返回 (未登记的测试文件, 声明行解析结果)。声明行形坏 = ValueError(RUNALL_DIRECTIVE_INVALID)。"""
    directives = runall_directives(runall_text)
    if directives["discover"]:
        return [path for path in test_files if path in directives["exclude"]], directives
    return [path for path in test_files if path not in runall_text and path.rsplit("/", 1)[-1] not in runall_text], directives


def _runall_directive_declaration() -> dict[str, Any]:
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (
        load_schema("config").get("configuration_sources", {}).get("project_json", {}).get("schema", {}).get("test_contract", {})
    ).get("runall_directives")
    if not isinstance(decl, dict) or not str(decl.get("prefix") or "").strip() or not isinstance(decl.get("directives"), dict):
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.test_contract.runall_directives 未声明或形坏")
    return decl


def runall_directives(text: str) -> dict[str, Any]:
    """AIPOS-F109 件④: 测试清单文件(test_contract.runall_path)内声明行的唯一解析(门交回检查与 run-all 执行器共用, 禁第二实现)。

    声明 = config.schema test_contract.runall_directives(行首注释 + 前缀 + 指令词)。返回:
      {discover: bool, exclude: {目标: 理由}, known_failures: {目标: 理由}}
    目标 = 相对产品仓根的文件路径, 或 pytest 节点 `<文件>::<节点>`。
    形坏(未声明的指令词 / 缺目标 / exclude 缺理由 / 重复目标 / discover 带参数)= ValueError("RUNALL_DIRECTIVE_INVALID: …")(fail-closed)。"""
    import re

    decl = _runall_directive_declaration()
    prefix = str(decl["prefix"]).strip()
    allowed = set(decl["directives"])
    line_re = re.compile(r"^\s*#\s*" + re.escape(prefix) + r"\s*(.*)$")
    out: dict[str, Any] = {"discover": False, "exclude": {}, "known_failures": {}}
    for lineno, line in enumerate(str(text).splitlines(), start=1):
        m = line_re.match(line)
        if not m:
            continue
        parts = m.group(1).strip().split(None, 2)
        word = parts[0] if parts else ""
        where = f"第 {lineno} 行 {line.strip()!r}"
        if word not in allowed:
            raise ValueError(f"RUNALL_DIRECTIVE_INVALID: {where} 指令词 {word!r} 未声明(允许 {sorted(allowed)}; config.schema test_contract.runall_directives)")
        if word == "discover":
            if len(parts) > 1:
                raise ValueError(f"RUNALL_DIRECTIVE_INVALID: {where} discover 不带参数")
            out["discover"] = True
            continue
        if len(parts) < 2:
            raise ValueError(f"RUNALL_DIRECTIVE_INVALID: {where} 缺目标(文件路径或 <文件>::<节点>)")
        target = parts[1]
        reason = parts[2].strip() if len(parts) > 2 else ""
        bucket = "exclude" if word == "exclude" else "known_failures"
        if word == "exclude" and not reason:
            raise ValueError(f"RUNALL_DIRECTIVE_INVALID: {where} exclude 须写理由(不执行的测试必须说明为何不执行)")
        if target in out["exclude"] or target in out["known_failures"]:
            raise ValueError(f"RUNALL_DIRECTIVE_INVALID: {where} 目标 {target!r} 重复声明")
        out[bucket][target] = reason
    return out


def default_lane_repo(governance_root: str | Path) -> str:
    """AIPOS-F78C: 卡缺 lane.repo 时的派生值(machine_zone 发布派生与 resolve_card_repo 同源):
    有清单 → repos.default 仓名; 无清单 → code_repo 路径; 缺声明 → 治理根自身(F78 现行)。"""
    repos = project_repos(governance_root)
    if repos["declared"]:
        return str(repos["default"])
    if repos["code_repo"] is not None:
        return str(repos["code_repo"])
    return str(governance_root)


def project_lane_keys(governance_root: str | Path) -> list[str]:
    """项目声明的全部 lane 键(仓清单仓名; 无清单 = 唯一仓路径)。唯一实现(machine_zone.declared_lanes 薄壳 / autonomy_policy 信封展示接替同读)。"""
    root = Path(governance_root)
    repos = project_repos(root)
    if repos["declared"]:
        return list(repos["items"])
    return [str(resolve_card_repo(root, {}))]


def repo_name_set(value: Any) -> list[str]:
    """AIPOS-F139: 仓集合的唯一序列化/解析(信封 task_selector_lane_repo 铸造/渲染/判定与 --lane 视图过滤共用, 禁第二路径)。

    值 → 去空、去重、保序的仓指称列表(仓名或绝对路径, 解析另走 resolve_card_repo / _match_repo_ref):
    None / "" / [] = [](不限); 单个字符串 = 单元素集合(存量单值信封 `task_selector_lane_repo: oak` 按此读, 文件不改写);
    字符串列表 = 集合本身(新铸信封 frontmatter 即落此列表)。CLI 写法 = 参数可重复(`--lane-repo a --lane-repo b`), 不按逗号拆分。
    其余类型(dict / 数字 / 列表含非字符串项)= ValueError(fail-closed, 不猜)。"""
    if value is None:
        return []
    if isinstance(value, str):
        items: list[Any] = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise ValueError(f"仓集合须为仓名字符串或其列表, 得到 {type(value).__name__}: {value!r}")
    names: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise ValueError(f"仓集合成员须为字符串, 得到 {type(item).__name__}: {item!r}")
        text = item.strip()
        if text and text not in names:
            names.append(text)
    return names


def governance_root_lane_ref() -> str:
    """AIPOS-F197 件①: 卡面 lane.repo「只写治理根」保留值(唯一声明 card.schema intent_face.lane.governance_root_ref.value)。
    缺 / 形不合 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = ((load_schema("card").get("intent_face") or {}).get("lane") or {}).get("governance_root_ref")
    value = decl.get("value") if isinstance(decl, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise SchemaLoadError("card.schema.json intent_face.lane.governance_root_ref.value 未声明(AIPOS-F197)")
    return value.strip()


def _match_repo_ref(ref: str, repos: dict[str, Any], governance_root: Path) -> Path | None:
    """仓引用(仓名或绝对路径)→ 清单内路径; 无清单时只允许 code_repo(缺则治理根自身)。匹配不到 = None。"""
    if repos["declared"]:
        if ref in repos["items"]:
            return repos["items"][ref]
        for path in repos["items"].values():
            if _same_path(Path(ref), path):
                return path
        return None
    allowed = repos["code_repo"] if repos["code_repo"] is not None else governance_root
    return allowed if _same_path(Path(ref), allowed) else None


def resolve_card_repo(
    governance_root: str | Path,
    card_frontmatter: dict[str, Any] | None,
    *,
    allow_governance_root: bool = True,
) -> Path:
    """AIPOS-F78C 件②: 按卡取仓的唯一解析函数(卡 frontmatter → 产品仓根 Path)。

    序: 卡 lane.repo(仓名/绝对路径)→ project.json repos 清单 → 路径;
        缺 lane.repo → repos.default → code_repo → 治理根自身(与 F78 lane 派生一致; 但 project.json 已建且无任何仓声明、
        治理根又不是 git 仓 = LANE_REPO_UNDECLARED, 不猜路径)。
    allow_governance_root=False: 最后一级「治理根自身」也不接受(F73D 前置一②: finalize --workspace-root 必须是声明的产品仓,
        禁把治理根当产品仓)= LANE_REPO_UNDECLARED。
    fail-closed: 解析不到清单内一项 = CardRepoUnresolved(LANE_REPO_UNDECLARED); 清单自身不一致 = REPOS_CONFLICT;
        解析到的路径不在盘上 = REPO_PATH_MISSING(出口 lybra project set-repo)。
    """
    root = Path(governance_root)
    fm = card_frontmatter if isinstance(card_frontmatter, dict) else {}
    lane = fm.get("lane") if isinstance(fm.get("lane"), dict) else {}
    ref = str(lane.get("repo") or "").strip()
    task_id = str(fm.get("task_id") or "<card>")
    repos = project_repos(root)
    if ref and ref == governance_root_lane_ref():
        # AIPOS-F197 件①: 「只写治理根」保留值 = 治理根自身(卡不写产品仓; card_needs_worktree 据此不建树)
        if ref in repos["items"]:
            raise CardRepoUnresolved("REPOS_CONFLICT", f"卡 {task_id} lane.repo={ref!r} 是「只写治理根」保留值(card.schema intent_face.lane."
                                                       f"governance_root_ref), 却也是 project.json repos.items 仓名; 出口: 仓改名")
        if not allow_governance_root:
            raise CardRepoUnresolved("LANE_REPO_UNDECLARED", f"卡 {task_id} lane.repo={ref!r} = 只写治理根(不写产品仓), 无产品仓可解析"
                                                             f"(此处须为产品仓)")
        return root
    if ref:
        matched = _match_repo_ref(ref, repos, root)
        if matched is None:
            if repos["declared"]:
                exit_text = f"出口: 卡 lane.repo 改为 repos.items 内仓名 {sorted(repos['items'])} 之一, 或在 project.json repos.items 声明该仓"
            else:
                allowed = repos["code_repo"] if repos["code_repo"] is not None else root
                exit_text = (f"project.json 无 repos 清单时 lane.repo 只允许等于 code_repo({allowed})或缺省。"
                             f"出口: 多仓项目在 project.json 声明 repos {{default, items}} 清单, 卡 lane.repo 写仓名(一卡一仓)")
            raise CardRepoUnresolved("LANE_REPO_UNDECLARED", f"卡 {task_id} lane.repo={ref!r} 不在项目仓清单内。{exit_text}")
        path = matched
    elif repos["declared"]:
        path = repos["items"][repos["default"]]
    elif repos["code_repo"] is not None:
        path = repos["code_repo"]
    elif allow_governance_root and (not repos["project_json_exists"] or (root / ".git").exists()):
        path = root  # 未注册的靶场根 / 治理根自身即产品仓(单根)
    elif not allow_governance_root:
        raise CardRepoUnresolved(
            "LANE_REPO_UNDECLARED",
            f"卡 {task_id} 无 lane.repo 且 project.json 无 repos/code_repo 声明, 治理根 {root} 不作产品仓(禁把治理根当产品仓)。"
            "出口: `lybra project set-repo <name> --code-repo <path>`(单仓)或在 project.json 声明 repos 清单(多仓)",
        )
    else:
        raise CardRepoUnresolved(
            "LANE_REPO_UNDECLARED",
            f"卡 {task_id} 无 lane.repo, project.json 无 repos/code_repo 声明, 治理根 {root} 亦不是 git 仓, 不猜路径。"
            "出口: `lybra project set-repo <name> --code-repo <path>`(单仓)或在 project.json 声明 repos 清单(多仓)",
        )
    if not path.is_dir():
        raise CardRepoUnresolved(
            "REPO_PATH_MISSING",
            f"卡 {task_id} 解析到的产品仓 {path} 不在盘上。出口: `lybra project set-repo <name> --code-repo <path>` 或修正 project.json repos.items",
        )
    return path


# ---------------------------------------------------------------------------
# AIPOS-F88 件③(承接 F65B): 根路径语义分域——两个命名函数各一处实现, 全仓「去哪找治理工作区 / 产品仓」只经此二者
# (home 根 = resolve_home_root, 既有, 非第三个根概念)。禁写死任何机器路径, 禁按某项目目录布局回退。
# ---------------------------------------------------------------------------


def _declared_root_from_connection(start: Path | None) -> Path | None:
    """自 start(缺省 cwd)向上首个 .lybra/connection.json 的治理根声明: governance_root, 缺则 workspace_root; 都缺 = None。
    connection.json 不可读/非 JSON = ValueError(fail-closed, 声明坏了不猜)。"""
    current = (start or Path.cwd()).expanduser().resolve()
    if current.is_file():
        current = current.parent
    from tools.aipos_cli.service_mode import connection_path  # AIPOS-F106 件④: connection.json 定位唯一实现(惰性导入防环)

    for candidate in [current, *current.parents]:
        conn = connection_path(candidate)
        if not conn.is_file():
            continue
        data = load_workspace_config(conn)
        declared = str(data.get("governance_root") or data.get("workspace_root") or "").strip()
        return Path(declared).expanduser() if declared else None
    return None


def governance_workspace_root(
    explicit: str | Path | None = None,
    *,
    start: Path | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    """AIPOS-F88 件③: 「治理工作区根」唯一命名入口(队列 / 卡 / 记录 / 信封 / project.json 所在根)。

    AIPOS-F144 件①: 实现委托 resolve_governance_root(读写共用唯一实现; 本入口 = 全局视图: established=False,
    allow_active_project=True)。序: explicit(CLI --workspace-root / --governance-root / --repo-root, 或调用方转交的环境变量值)
    > 环境变量 LYBRA_WORKSPACE_ROOT > 自 start(缺省 cwd)向上首个已建治理根 > 工位 .lybra/connection.json 声明的 governance_root
    (缺则 workspace_root)> 不在任何治理根内时才走 AIPOS-226 home 模型(活动项目)。原「结构识别」一级先查向上配置, 撞到
    ~/.lybra/config.json(全局配置)即进 home 模型、先于所在治理根 —— 他项目治理根下解析成活动项目(F144 病理), 已随委托修正。
    每级都以唯一结构判据 has_workspace_queue 验证, 不看路径名; 显式或声明指向非治理工作区 / 全不可解析 = FileNotFoundError(带出口)。
    """
    try:
        return resolve_governance_root(explicit, start=start, env=env, established=False,
                                       allow_active_project=True)["project_root"]
    except ProjectTargetError as exc:
        raise FileNotFoundError(
            f"治理工作区根不可解析: {exc.detail}; "
            "出口: 传 --workspace-root <治理根>, 或在工位 .lybra/connection.json 声明 governance_root"
        ) from exc


def product_repo_root(
    governance_root: str | Path | None = None,
    card_frontmatter: dict[str, Any] | None = None,
    *,
    allow_governance_root: bool = True,
) -> Path:
    """AIPOS-F88 件③: 「产品仓根」唯一命名入口。两种来源按是否给治理根区分, 均为既有单源(禁第二实现):
      - 给治理根 = 该项目(该卡)声明的产品仓: resolve_card_repo(卡 lane.repo → project.json repos → code_repo → 单根靶场);
        git / 工作树 / 产物所在。解析不到 = CardRepoUnresolved(fail-closed)。
      - 不给治理根 = 运行中 Lybra 代码所在仓: schema_loader.code_repo_schema_root()(schema/ 所在; 声明类读取用)。
    禁写死任何机器路径(原写死的产品仓机器路径缺省全部退役)。"""
    if governance_root is None:
        from tools.schema_loader import code_repo_schema_root

        return code_repo_schema_root()
    return resolve_card_repo(governance_root, card_frontmatter or {}, allow_governance_root=allow_governance_root)


def write_project_json(
    project_root: str | Path,
    name: str,
    *,
    code_repo: str | Path | None = None,
    registered_by: str = "owner",
    registered_at: str | None = None,
    preserve_registered_at: bool = True,
    collaboration_profile: dict[str, Any] | None = None,
    preserve_collaboration_profile: bool = True,
    adopt_file_layout: bool = False,
) -> Path:
    """Write <project_root>/project.json with provenance (M3).

    Schema: {project, code_repo, registered_at, registered_by, config_version:1,
    collaboration_profile} (sorted, 2-indent, trailing newline). `code_repo` is stored as an
    expanded absolute-ish string or null. When `preserve_registered_at` and an existing
    project.json already carries a `registered_at`, it is kept (so set-repo never clobbers the
    original creation provenance).
    
    AIPOS-335: collaboration_profile is optional. When preserve_collaboration_profile=True
    (default) and an existing project.json has collaboration_profile, it is preserved unless
    an explicit new value is passed. When collaboration_profile=None and no existing value,
    the field is omitted (backward compatible: old projects stay unchanged).
    """
    root = Path(project_root)
    path = project_json_path(root)

    existing = read_project_json(root) if (preserve_registered_at or preserve_collaboration_profile) else {}
    
    if preserve_registered_at:
        prior = str(existing.get("registered_at") or "").strip()
        if prior:
            registered_at = prior

    repo_value = str(Path(code_repo).expanduser()) if code_repo else None
    payload = {
        "project": str(name).strip(),
        "code_repo": repo_value,
        "registered_at": registered_at or iso_z(),
        "registered_by": registered_by,
        "config_version": 1,
    }
    
    # AIPOS-335: collaboration_profile 向后兼容处理
    # 优先级：显式传入 > 保留旧值 > 不写入（老项目维持原状）
    if collaboration_profile is not None:
        payload["collaboration_profile"] = collaboration_profile
    elif preserve_collaboration_profile and "collaboration_profile" in existing:
        payload["collaboration_profile"] = existing["collaboration_profile"]
    # else: 不写入 collaboration_profile（老项目维持无此字段状态）
    # AIPOS-F334: 新项目从建立起就用统一目录标准(采用时刻 = 登记时刻); 重写既有文件 = 保留原值
    if adopt_file_layout:
        payload["file_layout"] = {"adopted_at": payload["registered_at"]}
    elif "file_layout" in existing:
        payload["file_layout"] = existing["file_layout"]

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def scaffold_project(
    home_root: str | Path,
    name: str,
    *,
    code_repo: str | Path | None = None,
    registered_by: str = "owner",
    collaboration_profile: dict[str, Any] | None = None,
    lang: str | None = None,
) -> Path:
    """Owner scaffold of a fresh per-project truth root under the home.

    AIPOS-F277: lang = 建项目者的用户语言(i18n.resolve_language; 缺省 None = 缺省语言, 与改前逐字相同): 决策日志桩正文与首份阶段快照
    (阶段名 / 正文)按该语言写(文案 config.schema owner_texts.project_new)。

    Creates the full project tree (queue 4 states, records/drafts/orchestration, governance/,
    stage_archive/, workspace_artifacts/), a single-file governance/decision_log.md (ruling
    1=B) stub if absent, and project.json. Refuses to overwrite a non-empty existing root
    (teaching error). Directory shape is sourced from governance_paths() so there is one
    definition.
    
    AIPOS-335: collaboration_profile is optional. When provided, it will be written to
    project.json; when None, project.json will not have this field (for backward compatibility).

    AIPOS-F216 件②: 原 AIPOS-F24 大项D gate_rpc_url(门动词 lybra_project_new 写 connection.json 骨架)随该门动词删除——门动词自 F24
    起从未登记, 本参数无调用方; 工位接入凭据走 lybra roles enroll / onboarding 既有出口。
    """
    clean = str(name).strip()
    if not clean:
        raise ValueError("PROJECT_NAME_EMPTY: project name must be non-empty")
    root = project_root_for(home_root, clean)
    if root.exists() and any(root.iterdir()):
        raise FileExistsError(f"PROJECT_EXISTS: project root not empty: {root}")

    # AIPOS-F89 件① M8: 队列根 = 项目声明 paths.queue_root(新项目尚无 project.json = 声明 default), 唯一读取口 project_paths
    queue_root = Path(project_paths(root)["queue_root"])
    from tools.aipos_cli.task_loader import QUEUE_SKELETON_STATES

    for state in QUEUE_SKELETON_STATES:
        (queue_root / state).mkdir(parents=True, exist_ok=True)
    for sub in ("records", "drafts", "orchestration"):
        (root / "5_tasks" / sub).mkdir(parents=True, exist_ok=True)
    (root / "governance").mkdir(parents=True, exist_ok=True)

    paths = governance_paths(root)
    stage_archive_root(root).mkdir(parents=True, exist_ok=True)  # AIPOS-F145 件①: 阶段档案落点唯一读取口(新项目 = 声明缺省)
    paths["workspace_artifacts"].mkdir(parents=True, exist_ok=True)

    decision_log = paths["decision_log"]  # ruling 1=B: single file
    if not decision_log.exists():
        # AIPOS-F94 件②: 治理文档经声明驱动的唯一写入口 governance add doc 写(带 file_declarations.governance_doc 必填
        # frontmatter)——原裸写无 frontmatter 的桩被治理仓提交门 B② 拒, 向导第 1 步之后的落账(governance-commit --paths)必挡。
        from tools.aipos_cli.governance_add import add_doc

        from tools.aipos_cli.i18n import owner_text, pick

        written = add_doc(root, name=decision_log.stem, title=f"{clean} Decision Log",
                          body=pick(owner_text("project_new", "decision_log_body"), lang))
        if not written.get("ok") or Path(written["target_path"]) != decision_log:
            raise RuntimeError(f"DECISION_LOG_WRITE_FAILED: {written.get('error') or written.get('message')} "
                               f"(声明落点 {written.get('target_path')} ≠ {decision_log})")

    write_project_json(root, clean, code_repo=code_repo, registered_by=registered_by, collaboration_profile=collaboration_profile,
                       adopt_file_layout=True)

    # AIPOS-F92 件③: 首份阶段快照「项目创建」经既有单源 governance add stage(config.schema file_declarations.stage_archive_snapshot)
    # 写入 —— 阶段门判据不变(有快照才可转换), 新项目建成即满足(否则首次 finalize 必 BLOCK「no stage snapshot」, F89 N2)。
    write_project_created_snapshot(root, clean, registered_by=registered_by, lang=lang)

    return root


def project_created_stage_name(lang: str | None = None) -> str:
    """AIPOS-F92 件③ / AIPOS-F277: 新项目首份阶段快照的阶段名(project new 建项目即写; 阶段门 finalize.check_stage_archive_gate 判据不变,
    只认有快照)。按建项目者语言(owner_texts.project_new.stage_name; 缺省 = 缺省语言)。"""
    from tools.aipos_cli.i18n import owner_text, pick

    return pick(owner_text("project_new", "stage_name"), lang)


def write_project_created_snapshot(project_root: str | Path, name: str, *, registered_by: str, lang: str | None = None) -> Path:
    """AIPOS-F92 件③: 经 governance_add.add_stage(唯一写入口, 声明驱动)写首份阶段快照「项目创建」(AIPOS-F277: 阶段名与正文按 lang)。

    失败 = 抛 RuntimeError(fail-closed: 无快照的新项目首次 finalize 必被阶段门拦, 不静默放过)。返回快照路径。
    """
    from tools.aipos_cli.governance_add import add_stage
    from tools.aipos_cli.i18n import owner_text, pick

    root = Path(project_root)
    body = pick(owner_text("project_new", "stage_body", name=name, registered_by=registered_by), lang)
    result = add_stage(root, stage_name=project_created_stage_name(lang), body=body)
    if not result.get("ok"):
        raise RuntimeError(f"STAGE_SNAPSHOT_WRITE_FAILED: {result.get('error') or result.get('message')}")
    return Path(result["target_path"])


# ---------------------------------------------------------------------------
# AIPOS-F135 件①: 排他文件锁唯一实现(fcntl.flock)。project.json 写路径(update_project_json, F123 件②)与 finalize 同仓合入串行
# (finalize._repo_merge_lock)共用本函数; 产品源码其余处禁再写 fcntl.flock(不变量夹具 tests/test_aipos_f135_finalize_repo_serial.py)。
# 不起锁服务、不写 pid 文件判活: 锁随持有进程退出由内核释放(崩溃不留死锁)。
# ---------------------------------------------------------------------------

class FileLockBusy(RuntimeError):
    """非阻塞取锁时锁已被他方持有(fail-closed: 调用方据此出「进行中, 可重试」出口, 不排队也不抢)。"""


@contextlib.contextmanager
def exclusive_flock(handle: Any, *, wait: bool = True, seconds: float | None = None) -> Iterator[None]:
    """对已打开文件句柄加排他锁(fcntl.flock LOCK_EX), 退出时解锁。wait=False = 非阻塞: 已被持有即抛 FileLockBusy。
    seconds(AIPOS-F332)= 最多等这么久, 到时仍被持有 = FileLockBusy; 缺省一直等。"""
    import fcntl

    flags = fcntl.LOCK_EX if wait and seconds is None else fcntl.LOCK_EX | fcntl.LOCK_NB
    deadline = time.monotonic() + (seconds if wait and seconds is not None else 0)
    while True:
        try:
            fcntl.flock(handle.fileno(), flags)
            break
        except BlockingIOError as exc:
            if time.monotonic() >= deadline:
                raise FileLockBusy(f"排他锁已被持有: {getattr(handle, 'name', handle)}") from exc
            time.sleep(0.05)
    try:
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# AIPOS-F123 件②: project.json 唯一写路径(set-repo / set-repos / set-workstation / set-paths 共用; 禁第二份写实现)。
# 排他锁 = fcntl.flock 加在 project.json 自身(inode 不变: 原位改写, 不用 rename, 并发写方排队而非各写各的);
# 写后可选复核(读取口)不过 = 还原原文并原样上抛; dry_run = 只算 diff 零写入。
# AIPOS-F125: 两阶段(缺省预演 / --confirm 才写)对四个写命令同一语义(声明 verbs.schema two_phase_protocol.project_json_writers);
# 预演 = 本函数 dry_run(diff + 写前预检: 同一读取口校验将写入的内容, 不合 = 原样上抛, 预演即报错)。
# ---------------------------------------------------------------------------

def update_project_json(
    project_root: str | Path,
    mutate: Any,
    *,
    verify: Any = None,
    dry_run: bool = False,
    lock_seconds: float | None = None,
) -> dict[str, Any]:
    """读-改-写 project.json 的唯一实现。lock_seconds = 等锁上限(FileLockBusy; 缺省一直等)。mutate(data) 原地修改 JSON 对象(可抛声明错误 = 不写);
    verify = 产品读取口(签名 verify(project_root, *, project=None)): 写前以 project=<将写入的内容> 预检(预演与写入同走,
    抛 = 零写入原样上抛), 写后以盘上文件复核(抛 = 还原原文后上抛)。

    返回 {project_json, dry_run, changed, written, diff(unified diff 文本, 无改动为空串)}。
    项目未建(无 project.json)= FileNotFoundError; 文件不是 JSON 对象 = ValueError。"""
    import difflib

    path = project_json_path(project_root)
    if not path.is_file():
        raise FileNotFoundError(f"{path} 不存在(项目未建; 先 lybra project new)")
    with open(path, "r+", encoding="utf-8") as handle, (  # AIPOS-F332: 给了等锁上限才限时
            exclusive_flock(handle) if lock_seconds is None else exclusive_flock(handle, seconds=lock_seconds)):  # AIPOS-F135: 锁唯一实现
        original = handle.read()
        data = json.loads(original)
        if not isinstance(data, dict):
            raise ValueError(f"{path} 不是 JSON 对象")
        mutate(data)
        rendered = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        diff = "".join(difflib.unified_diff(
            original.splitlines(keepends=True), rendered.splitlines(keepends=True),
            fromfile=f"{path} (当前)", tofile=f"{path} (写入后)"))
        result = {"project_json": str(path), "dry_run": dry_run, "changed": rendered != original, "written": False,
                  "diff": diff}
        if verify is not None:
            verify(Path(project_root), project=json.loads(rendered))  # AIPOS-F125: 写前预检(预演即报错, 零写入)
        if dry_run or rendered == original:
            return result

        def _rewrite(text: str) -> None:  # 直接写描述符: 写到一半失败时没有缓冲残留, 还原写得回去(AIPOS-F356)
            fd, body = handle.fileno(), text.encode("utf-8")
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            while body:
                body = body[os.write(fd, body):]
            os.fsync(fd)

        try:
            _rewrite(rendered)
            if verify is not None:
                verify(Path(project_root))
        except BaseException:
            _rewrite(original)  # 写到一半失败(AIPOS-F356)或复核不过: 还原原文(不留半成品), 原异常上抛
            raise
        result["written"] = True
        return result


class PathsDeclarationError(ValueError):
    """`lybra project set-paths` 的键/值不合 config.schema project_json.paths 声明(fail-closed, project.json 不动)。
    code ∈ config.schema project_json.paths.reject_codes。problems = 全部问题(一次列全)。"""

    def __init__(self, code: str, problems: list[str]):
        super().__init__(f"{code}: " + "; ".join(problems))
        self.code = code
        self.problems = list(problems)


def _paths_reject_codes() -> dict[str, str]:
    from tools.schema_loader import SchemaLoadError, load_schema

    codes = ((((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {})
             .get("paths") or {}).get("reject_codes")
    if not isinstance(codes, dict) or not {"PATHS_KEY_UNKNOWN", "PATHS_VALUE_INVALID"} <= set(codes):
        raise SchemaLoadError("config.schema.json project_json.paths.reject_codes(PATHS_KEY_UNKNOWN / PATHS_VALUE_INVALID)未声明")
    return codes


def adoption_paths_declaration() -> dict[str, Any]:
    """AIPOS-F124 件②: config.schema project_json.paths.adoption(收编前须显式声明的落点键 + 拒因 ADOPT_PATHS_UNDECLARED 文案)。
    键须是 paths.schema 声明的键; 缺 / 形不合 = SchemaLoadError(fail-closed)。读取方 queue_mutation.adoption_paths_refusal。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = ((((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {})
            .get("paths") or {}).get("adoption")
    keys = decl.get("required_declared_keys") if isinstance(decl, dict) else None
    guard = ((decl.get("guards") or {}).get("ADOPT_PATHS_UNDECLARED") if isinstance(decl, dict) else None)
    known = _project_paths_declaration()
    if (not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k in known for k in keys)
            or not isinstance(guard, dict) or not guard.get("error_message") or not guard.get("next_step")):
        raise SchemaLoadError("config.schema.json project_json.paths.adoption(required_declared_keys ⊆ paths.schema / "
                              "guards.ADOPT_PATHS_UNDECLARED{error_message, next_step})未声明")
    return decl


def _coerce_paths_value(key: str, raw: str, spec: dict[str, Any]) -> tuple[Any, str | None]:
    """按声明把 CLI 串值转为 project.json 值: boolean 只认 true/false; enum 须在值域; 其余为非空单行串。返回 (值, 问题|None)。"""
    text = str(raw if raw is not None else "")
    kind = str(spec.get("type") or "string")
    if kind == "boolean":
        lowered = text.strip().lower()
        if lowered not in ("true", "false"):
            return None, f"{key}={text!r} 须为 true 或 false(声明 type=boolean)"
        return lowered == "true", None
    if not text.strip() or "\n" in text or "\r" in text:
        return None, f"{key} 的值须为非空单行串, 得到 {text!r}"
    enum = [str(v) for v in (spec.get("enum") or [])]
    if enum and text.strip() not in enum:
        return None, f"{key}={text.strip()!r} 不在声明值域 {enum}"
    return text.strip(), None


def set_project_paths(project_root: str | Path, pairs: list[tuple[str, str]], *, dry_run: bool = True) -> dict[str, Any]:
    """AIPOS-F123 件②: `lybra project set-paths` 的唯一实现——写 project.json paths.<键>(可多对, 其余键原样保留)。

    校验 = config.schema project_json.paths.schema 声明(未知键 PATHS_KEY_UNKNOWN; 值不合 PATHS_VALUE_INVALID; 问题一次列全,
    任一不合 = 整批不写)。写入经 update_project_json(与 set-repos 同一写路径与锁), 写后经唯一读取口 project_paths 复核。
    dry_run(缺省)= 只给 diff 零写入。返回 {project_json, dry_run, written, changes:[{key, before, after}], diff}。"""
    codes = _paths_reject_codes()
    decl = _project_paths_declaration()
    if not pairs:
        raise PathsDeclarationError("PATHS_VALUE_INVALID", ["至少给一对 --key/--value"])
    unknown = [str(k) for k, _ in pairs if str(k) not in decl]
    if unknown:
        raise PathsDeclarationError("PATHS_KEY_UNKNOWN", [
            f"{k}: {codes['PATHS_KEY_UNKNOWN']}(可写键: {', '.join(sorted(decl))})" for k in unknown])
    problems: list[str] = []
    values: dict[str, Any] = {}
    for key, raw in pairs:
        if key in values:
            problems.append(f"{key} 重复给出")
            continue
        value, problem = _coerce_paths_value(key, raw, decl[key] if isinstance(decl[key], dict) else {})
        if problem:
            problems.append(problem)
        else:
            values[key] = value
    if problems:
        raise PathsDeclarationError("PATHS_VALUE_INVALID", problems)
    path = project_json_path(project_root)
    changes: list[dict[str, Any]] = []

    def _mutate(data: dict[str, Any]) -> None:
        current = data.get("paths") if data.get("paths") is not None else {}
        if not isinstance(current, dict):
            raise PathsDeclarationError("PATHS_VALUE_INVALID", [f"{path} 现有 paths 段不是 JSON 对象, 先人工核对"])
        for key, value in values.items():
            changes.append({"key": key, "before": current.get(key), "after": value})
            current[key] = value
        data["paths"] = current

    outcome = update_project_json(project_root, _mutate, verify=project_paths, dry_run=dry_run)
    from tools.aipos_cli.file_layout import legacy_only_note

    return {"project_json": str(path), "dry_run": dry_run, "written": outcome["written"], "changed": outcome["changed"],
            "changes": changes, "diff": outcome["diff"], "notes": legacy_only_note(project_paths(project_root), list(values))}


def set_project_repos(
    home_root: str | Path,
    name: str,
    items: dict[str, str | Path],
    *,
    default: str,
    no_deploy: list[str] | tuple[str, ...] = (),
    no_push: list[str] | tuple[str, ...] = (),
    dry_run: bool = False,
) -> dict[str, Any]:
    """AIPOS-F92 件②: 声明项目产品仓 —— project.json `repos {default, items}` + `code_repo`(= items[default] 兼容别名)。
    AIPOS-F135 件③: no_deploy = 「本仓不部署」仓名(须在 items 内; 整段声明: 未给 = 不写该键, 即缺省 [])。
    AIPOS-F310 件②: no_push = 「本仓只本地合入、不推送」仓名(与 no_deploy 同构: 须在 items 内; 整段声明: 未给 = 不写该键, 即缺省 [])。

    项目须已建(resolve_project_root, 无 lazy-create)。其余 project.json 键原样保留(只改 repos / code_repo)。
    校验 = 唯一读取口 project_repos()(config.schema project_json.repos 声明: 绝对路径 / default ∈ items / code_repo 一致);
    写前预检不过 = 零写入抛 CardRepoUnresolved(REPOS_CONFLICT); 写后复核不过 = 原文件还原后上抛, 不留半成品。
    AIPOS-F125: dry_run = 只预演(diff + 校验, 零写入; CLI 缺省)。返回 project_repos(将写入的内容) + project_json 路径
    + update_project_json 结果(dry_run / changed / written / diff)。
    """
    root = resolve_project_root(home_root, name)
    clean_items = {str(k).strip(): str(Path(str(v).strip()).expanduser()) for k, v in items.items()}
    staged: dict[str, Any] = {}

    def _mutate(data: dict[str, Any]) -> None:
        data["repos"] = {"default": str(default).strip(), "items": clean_items}
        if no_deploy:
            data["repos"]["no_deploy"] = sorted({str(n).strip() for n in no_deploy})
        if no_push:
            data["repos"]["no_push"] = sorted({str(n).strip() for n in no_push})
        data["code_repo"] = clean_items.get(str(default).strip())
        staged["project"] = data

    # AIPOS-F123 件②: 写入经 project.json 唯一写路径(锁 + 写前预检/写后复核经读取口 project_repos, 不合 = 不写/还原原文件)
    outcome = update_project_json(root, _mutate, verify=project_repos, dry_run=dry_run)
    return {**project_repos(root, project=staged["project"]), **outcome, "project_json": project_json_path(root)}


def update_project_repo(
    home_root: str | Path,
    name: str,
    code_repo: str | Path,
    *,
    registered_by: str = "owner",
    dry_run: bool = False,
) -> dict[str, Any]:
    """`lybra project set-repo` 的唯一实现: 改已建项目的 code_repo(单仓别名), registered_at 原样保留, registered_by = 本次写方。

    项目须已建(resolve_project_root 的 PROJECT_NOT_ESTABLISHED 原样上抛, 无 lazy-create — ruling 2=a)。
    AIPOS-F125: 经 project.json 唯一写路径 update_project_json(锁 + 读取口 project_repos 写前预检/写后复核), 其余键原样保留
    (原 write_project_json 整文件重写会丢 repos / paths / workstations 等段); 已声明 repos 而 code_repo ≠ items[default]
    = REPOS_CONFLICT 零写入(多仓改用 set-repos)。dry_run = 只预演(diff + 校验, 零写入; CLI 缺省)。
    返回 {project_root, code_repo} + update_project_json 结果(dry_run / changed / written / diff)。"""
    root = resolve_project_root(home_root, name)
    repo_value = str(Path(code_repo).expanduser()) if code_repo else None

    def _mutate(data: dict[str, Any]) -> None:
        data["project"] = str(name).strip()
        data["code_repo"] = repo_value
        if not str(data.get("registered_at") or "").strip():
            data["registered_at"] = iso_z()
        data["registered_by"] = registered_by
        data["config_version"] = 1

    outcome = update_project_json(root, _mutate, verify=project_repos, dry_run=dry_run)
    return {"project_root": root, "code_repo": repo_value, **outcome}


# ---------------------------------------------------------------------------
# AIPOS-F110 件②: 跨机工位开工材料声明(project.json workstations.<实例>; 声明表 config.schema
# configuration_sources.project_json.schema.workstations)。唯一读取口 project_workstation / 唯一写入口 set_project_workstation。
# ---------------------------------------------------------------------------

class WorkstationDeclarationError(ValueError):
    """跨机工位材料声明不可用(fail-closed)。code ∈ config.schema project_json.schema.workstations.reject_codes。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.reason = message


def _workstations_declaration() -> dict[str, Any]:
    """config.schema project_json.schema.workstations(键表 + 拒因码)。缺 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}).get("workstations")
    if not isinstance(decl, dict) or not isinstance(decl.get("schema"), dict) or not isinstance(decl.get("reject_codes"), dict):
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.workstations(schema / reject_codes)未声明")
    return decl


def _validate_workstation_entry(instance: str, entry: Any, decl: dict[str, Any]) -> dict[str, str]:
    from tools.aipos_cli.harness_launch import credential_flagged

    if not isinstance(entry, dict):
        raise WorkstationDeclarationError("WORKSTATION_MATERIAL_INVALID", f"workstations.{instance} 须为 JSON 对象, 得到 {type(entry).__name__}")
    out: dict[str, str] = {}
    for key, spec in decl["schema"].items():
        if not (isinstance(spec, dict) and spec.get("required")):
            continue
        value = entry.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            raise WorkstationDeclarationError("WORKSTATION_MATERIAL_UNDECLARED", f"workstations.{instance}.{key} 未声明")
        if not isinstance(value, str) or "\n" in value or "\r" in value:
            raise WorkstationDeclarationError("WORKSTATION_MATERIAL_INVALID", f"workstations.{instance}.{key} 须为非空单行串")
        if credential_flagged(value):  # 凭据判据与进度打码同一实现(凭据字样 / 长不透明串; AIPOS-F289: 人读字段口径不随进度打码放宽)
            raise WorkstationDeclarationError("WORKSTATION_MATERIAL_INVALID",
                                              f"workstations.{instance}.{key} 含凭据字样或长不透明串(开工提示禁含凭据)")
        out[key] = value.strip()
    return out


def project_workstation(project_root: str | Path, instance: str) -> dict[str, str]:
    """跨机工位 instance 的开工材料声明 {gate_ssh_alias, material_access}。未声明/形不合 = WorkstationDeclarationError;
    project.json 不可读 = 原异常上抛(OSError / ValueError, 不吞成未声明)。只读。"""
    decl = _workstations_declaration()
    data = read_project_json(project_root)
    workstations = data.get("workstations")
    if workstations is None:
        raise WorkstationDeclarationError("WORKSTATION_MATERIAL_UNDECLARED",
                                          f"{project_json_path(project_root)} 无 workstations 段(实例 {instance} 未声明)")
    if not isinstance(workstations, dict):
        raise WorkstationDeclarationError("WORKSTATION_MATERIAL_INVALID", "project.json workstations 须为 JSON 对象(键 = 实例名)")
    if instance not in workstations:
        raise WorkstationDeclarationError("WORKSTATION_MATERIAL_UNDECLARED",
                                          f"{project_json_path(project_root)} workstations 下无实例 {instance}")
    return _validate_workstation_entry(instance, workstations[instance], decl)


class LaunchGuardDeclarationError(ValueError):
    """project.json launch_guard 段不合声明(fail-closed: 拒拉起, 不当缺省放行也不静默关)。code ∈ config.schema launch_guard.reject_codes。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


def project_launch_guard(project_root: str | Path) -> dict[str, Any]:
    """AIPOS-F165 件③: loop 拉起禁提权开关的唯一读取口(声明 config.schema project_json.schema.launch_guard)。
    返回 {no_new_privs: bool, owner_approval_ref: str | None, declared: bool}; 缺段 = 缺省开(声明 default)。
    段形不合 / 关闭而缺 owner_approval_ref = LaunchGuardDeclarationError; project.json 不可读 = 原异常上抛(不吞成缺省)。只读。"""
    from tools.aipos_cli.harness_launch import credential_flagged
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}).get("launch_guard")
    fields = decl.get("schema") if isinstance(decl, dict) else None
    if not isinstance(fields, dict) or "no_new_privs" not in fields or "owner_approval_ref" not in fields \
            or not isinstance(decl.get("reject_codes"), dict) or len(decl["reject_codes"]) != 1:
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.launch_guard(schema / reject_codes)未声明")
    code = next(iter(decl["reject_codes"]))
    default = fields["no_new_privs"].get("default")
    if not isinstance(default, bool):
        raise SchemaLoadError("config.schema.json project_json.schema.launch_guard.no_new_privs.default 须为布尔")
    raw = read_project_json(project_root).get("launch_guard")
    if raw is None:
        return {"no_new_privs": default, "owner_approval_ref": None, "declared": False}
    where = f"{project_json_path(project_root)} launch_guard"
    if not isinstance(raw, dict):
        raise LaunchGuardDeclarationError(code, f"{where} 须为 JSON 对象, 得到 {type(raw).__name__}")
    unknown = sorted(set(raw) - set(fields))
    if unknown:
        raise LaunchGuardDeclarationError(code, f"{where} 含未声明的键 {unknown}(只认 {sorted(fields)})")
    enabled = raw.get("no_new_privs", default)
    if not isinstance(enabled, bool):
        raise LaunchGuardDeclarationError(code, f"{where}.no_new_privs 须为布尔 true/false, 实为 {enabled!r}")
    auth = raw.get("owner_approval_ref")
    if auth is not None and (not isinstance(auth, str) or not auth.strip() or "\n" in auth or "\r" in auth
                             or credential_flagged(auth)):
        raise LaunchGuardDeclarationError(code, f"{where}.owner_approval_ref 须为非空单行串且不含凭据字样, 实为 {auth!r}")
    if not enabled and auth is None:
        raise LaunchGuardDeclarationError(code, f"{where}.no_new_privs=false 而缺 owner_approval_ref(关闭禁提权须 Owner 授权引用)")
    return {"no_new_privs": enabled, "owner_approval_ref": auth.strip() if isinstance(auth, str) else None, "declared": True}


def set_project_workstation(project_root: str | Path, instance: str, *, gate_ssh_alias: str, material_access: str,
                            dry_run: bool = False) -> dict[str, Any]:
    """写 project.json workstations.<instance>(其余键原样保留); 写前按声明校验(不合 = 不写, 抛 WorkstationDeclarationError)。
    AIPOS-F125: dry_run = 只预演(diff + 校验, 零写入; CLI 缺省)。
    返回 {project_json, instance, 声明值} + update_project_json 结果(dry_run / changed / written / diff)。"""
    decl = _workstations_declaration()
    instance = str(instance or "").strip()
    if not instance or any(c.isspace() for c in instance):
        raise WorkstationDeclarationError("WORKSTATION_MATERIAL_INVALID", f"实例名须为非空且不含空白: {instance!r}")
    entry = _validate_workstation_entry(instance, {"gate_ssh_alias": gate_ssh_alias, "material_access": material_access}, decl)
    path = project_json_path(project_root)

    def _mutate(data: dict[str, Any]) -> None:
        workstations = data.get("workstations") if data.get("workstations") is not None else {}
        if not isinstance(workstations, dict):
            raise WorkstationDeclarationError("WORKSTATION_MATERIAL_INVALID", f"{path} workstations 须为 JSON 对象")
        workstations[instance] = entry
        data["workstations"] = workstations

    # AIPOS-F123 件②: 写入经 project.json 唯一写路径(与 set-repos / set-paths 同一把锁)
    outcome = update_project_json(project_root, _mutate, dry_run=dry_run)
    return {**outcome, "project_json": str(path), "instance": instance, **entry}


# ---------------------------------------------------------------------------
# AIPOS-F143 件②: 项目执行方式声明 project.json execution(声明 config.schema project_json.schema.execution)。
# 唯一读取口 project_execution(起草缺省 / 发卡核身份同读); 唯一写入口 enrollment.set_project_execution(`lybra project set-execution`;
# 写前须核实例接入, 放在 enrollment 侧——本模块在 finalize 合并前预载闭包内, 不引入接入模块依赖)。
# ---------------------------------------------------------------------------

class ExecutionDeclarationError(ValueError):
    """execution 段不合声明 / 实例未接入(fail-closed, project.json 不动)。code ∈ config.schema project_json.execution.reject_codes。"""

    def __init__(self, code: str, problems: list[str]):
        super().__init__(f"{code}: " + "; ".join(problems))
        self.code = code
        self.problems = list(problems)


def execution_declaration() -> dict[str, Any]:
    """config.schema project_json.schema.execution(键表 + 拒因码)。缺 / 形不合 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}).get("execution")
    keys = decl.get("schema") if isinstance(decl, dict) else None
    codes = decl.get("reject_codes") if isinstance(decl, dict) else None
    if (not isinstance(keys, dict) or not {"default_mode", "subagent_executor", "pi_allowed_task_modes", "pi_executor", "auditor"} <= set(keys)
            or not isinstance((keys.get("default_mode") or {}).get("enum"), list)
            or not isinstance(codes, dict)
            or not all(isinstance(codes.get(k), str) and codes[k] for k in (
                "EXECUTION_DECLARATION_INVALID", "EXECUTION_INSTANCE_NOT_ENROLLED"))):
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.execution(schema {default_mode, "
                              "subagent_executor, pi_allowed_task_modes, pi_executor, auditor} / reject_codes)未声明齐")
    return decl


def _execution_instance(value: Any, key: str, problems: list[str], *, required: bool) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            problems.append(f"{key} 必填(实例名)")
        return None
    if not isinstance(value, str) or any(ch.isspace() for ch in value.strip()):
        problems.append(f"{key}={value!r} 须为不含空白的实例名")
        return None
    return value.strip()


def project_execution(project_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """project.json execution 段 → 规范化视图 {default_mode, subagent_executor, pi_allowed_task_modes, pi_executor, auditor};
    缺段 = None(未声明, 行为不变)。形不合 = ExecutionDeclarationError(EXECUTION_DECLARATION_INVALID, 问题一次列全)。
    project = 将写入的内容(update_project_json 写前预检); 缺省读盘(project.json 读不出 = 原异常上抛, 不吞成未声明)。只读, 不核身份。"""
    from tools.schema_loader import get_enum_values

    decl = execution_declaration()
    data = project if project is not None else read_project_json(project_root)
    raw = data.get("execution") if isinstance(data, dict) else None
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ExecutionDeclarationError("EXECUTION_DECLARATION_INVALID", ["execution 须为 JSON 对象"])
    keys = decl["schema"]
    problems = [f"未知键 {k}(可写键: {', '.join(keys)})" for k in raw if k not in keys]
    modes = [str(m) for m in keys["default_mode"]["enum"]]
    mode = raw.get("default_mode", keys["default_mode"].get("default"))
    if mode not in modes:
        problems.append(f"default_mode={mode!r} 不在值域 {modes}")
    subagent = _execution_instance(raw.get("subagent_executor"), "subagent_executor", problems, required=True)
    auditor = _execution_instance(raw.get("auditor"), "auditor", problems, required=True)
    pi_exec = _execution_instance(raw.get("pi_executor"), "pi_executor", problems, required=False)
    allowed_raw = raw.get("pi_allowed_task_modes", [])
    task_modes = set(get_enum_values("task_mode"))
    allowed: list[str] = []
    if not isinstance(allowed_raw, list):
        problems.append("pi_allowed_task_modes 须为列表")
    else:
        for item in allowed_raw:
            if not isinstance(item, str) or item not in task_modes:
                problems.append(f"pi_allowed_task_modes 含 {item!r}, 不在 enums.schema task_mode 值域 {sorted(task_modes)}")
            elif item not in allowed:
                allowed.append(item)
    if allowed and not pi_exec:
        problems.append("pi_allowed_task_modes 非空时须声明 pi_executor")
    if auditor and auditor in {subagent, pi_exec}:
        problems.append(f"auditor={auditor} 与执行者同一实例(审计恒为独立 pi 工位)")
    problems.extend(_pi_models_problems(raw.get("pi_models")))  # AIPOS-F169: pi 模型声明同段同一校验(视图不含, 读取口 project_pi_models)
    problems.extend(_subagent_max_wait_problems(raw.get("subagent_max_wait")))  # AIPOS-F185 件①: 同段同一校验(视图不含, 读取口 project_subagent_max_wait)
    problems.extend(_milestone_parallel_problems(raw.get("milestone_parallel")))  # AIPOS-F352(视图不含, 读取口 project_milestone_parallel)
    problems.extend(_subagent_launch_problems(raw.get("subagent_launch")))  # AIPOS-F352(视图不含, 读取口 project_subagent_launch)
    # AIPOS-F284: 能力执行实例声明同段同一校验(视图不含, 读取口 project_capability_executors)
    problems.extend(_capability_executors_problems(raw.get("capability_executors"), clash={"auditor": auditor, "pi_executor": pi_exec}))
    # AIPOS-F301: 策略化执行路由覆盖同段同一校验(视图不含, 读取口 project_execution_routing)
    problems.extend(_execution_routing_problems(raw.get("routing"), pi_executor=pi_exec))
    if problems:
        raise ExecutionDeclarationError("EXECUTION_DECLARATION_INVALID", problems)
    return {"default_mode": mode, "subagent_executor": subagent, "pi_allowed_task_modes": allowed, "pi_executor": pi_exec,
            "auditor": auditor}


def _subagent_max_wait_problems(value: Any) -> list[str]:
    """AIPOS-F185 件①: execution.subagent_max_wait 形判定(config.schema project_json.execution.schema.subagent_max_wait): 缺 / null = 合规;
    否则须为 ≥ 声明 minimum 的数(非布尔)。"""
    if value is None:
        return []
    minimum = execution_declaration()["schema"].get("subagent_max_wait", {}).get("minimum", 1)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < minimum:
        return [f"subagent_max_wait={value!r} 须为 ≥{minimum} 的秒数(或省略 = 用 verbs.schema lybra_loop.wait_limits 缺省)"]
    return []


def _milestone_parallel_problems(value: Any) -> list[str]:
    """AIPOS-F352: execution.milestone_parallel 形判定(缺 / null = 合规; 否则正整数)。"""
    if value is None or (isinstance(value, int) and not isinstance(value, bool) and value >= 1):
        return []
    return [f"milestone_parallel={value!r} 须为正整数(或省略 = 一次一张)"]


def project_milestone_parallel(project_root: str | Path) -> int | None:
    """AIPOS-F352: 按里程碑推进时同时做几张卡(project.json execution.milestone_parallel 唯一读取口); 未声明 = None。"""
    data = read_project_json(project_root)
    if project_execution(project_root, project=data) is None:
        return None
    return data["execution"].get("milestone_parallel")


def _subagent_launch_problems(value: Any) -> list[str]:
    """AIPOS-F352: execution.subagent_launch 形判定(缺 / null = 关闭)。"""
    from tools.aipos_cli.autonomy_policy import subagent_launch_templates
    from tools.aipos_cli.harness_launch import credential_flagged

    if value is None:
        return []
    if not isinstance(value, dict) or set(value) - {"harness", "args", "owner_ref"}:
        return ["subagent_launch 须为对象 {harness, args, owner_ref}"]
    out: list[str] = []
    known = subagent_launch_templates()
    if value.get("harness") not in known:
        out.append(f"subagent_launch.harness={value.get('harness')!r} 没有子 agent 命令模板(可用: {sorted(known)})")
    args = value.get("args") or []
    if not isinstance(args, list) or any(not isinstance(a, str) or not a.strip() or "\n" in a or credential_flagged(a) for a in args):
        out.append("subagent_launch.args 须为非空单行字符串列表, 不含凭据")
    else:
        words = execution_declaration()["schema"]["subagent_launch"]["refused_arg_words"]
        out += [f"subagent_launch.args 不许含 {a!r}(关掉工具自身的权限保护)" for a in args if any(w in a.lower() for w in words)]
    ref = str(value.get("owner_ref") or "").strip()
    if not ref or "\n" in ref or credential_flagged(ref):
        out.append("subagent_launch.owner_ref 须为非空单行串, 不含凭据")
    return out


def project_subagent_launch(project_root: str | Path) -> dict[str, Any] | None:
    """AIPOS-F352: 自动拉起子 agent 的声明(project.json execution.subagent_launch 唯一读取口)→ {harness, args, owner_ref}; 未声明 = None。"""
    data = read_project_json(project_root)
    if project_execution(project_root, project=data) is None or not data["execution"].get("subagent_launch"):
        return None
    raw = data["execution"]["subagent_launch"]
    return {"harness": raw["harness"], "args": list(raw.get("args") or []), "owner_ref": raw["owner_ref"]}


def _capability_executors_problems(value: Any, *, clash: dict[str, str | None] | None = None) -> list[str]:
    """AIPOS-F284: execution.capability_executors 形判定(config.schema project_json.execution.schema.capability_executors): 缺 / null = 合规;
    否则须为 {<实例>: {host: 非空无空白串, capabilities: 非空无重复列表, 值 ∈ enums.schema host_capability}}, 实例不等于 auditor / pi_executor。"""
    from tools.schema_loader import get_enum_values

    if value is None:
        return []
    if not isinstance(value, dict):
        return ["capability_executors 须为 {<实例>: {host, capabilities}} 对象"]
    allowed = list(get_enum_values("host_capability"))
    problems: list[str] = []
    for name, entry in value.items():
        label = f"capability_executors.{name}"
        if not isinstance(name, str) or not name.strip() or any(ch.isspace() for ch in name):
            problems.append(f"{label}: 实例名须为不含空白的非空串")
            continue
        if not isinstance(entry, dict) or set(entry) != {"host", "capabilities"}:
            problems.append(f"{label} 须恰为 {{host, capabilities}}")
            continue
        host, caps = entry.get("host"), entry.get("capabilities")
        if not isinstance(host, str) or not host.strip() or any(ch.isspace() for ch in host):
            problems.append(f"{label}.host={host!r} 须为不含空白的主机名(接入登记 land 事件 host=)")
        if (not isinstance(caps, list) or not caps or len(set(map(str, caps))) != len(caps)
                or any(not isinstance(c, str) or c not in allowed for c in caps)):
            problems.append(f"{label}.capabilities={caps!r} 须为非空无重复列表, 每项 ∈ enums.schema host_capability {allowed}")
        for key, other in (clash or {}).items():
            if other and other == name:
                problems.append(f"{label}: 与 {key} 同一实例(能力执行实例须为子 agent 执行实例)")
    return problems


def project_capability_executors(project_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """AIPOS-F284: project.json execution.capability_executors 的唯一读取口 → {<实例>: {host, capabilities}}(声明序)。未声明 execution /
    缺键 / null = {}。形不合 = ExecutionDeclarationError(经 project_execution 同一校验, 不吞)。"""
    data = project if project is not None else read_project_json(project_root)
    if project_execution(project_root, project=data) is None:
        return {}
    value = data["execution"].get("capability_executors") or {}
    return {str(k): {"host": str(v["host"]), "capabilities": [str(c) for c in v["capabilities"]]} for k, v in value.items()}


def project_subagent_max_wait(project_root: str | Path, *, project: dict[str, Any] | None = None) -> float | None:
    """AIPOS-F185 件①: project.json execution.subagent_max_wait 的唯一读取口(loop_driver.loop_wait_limit 读)。未声明 execution / 缺键 /
    null = None(用 verbs.schema 声明缺省)。形不合 = ExecutionDeclarationError(经 project_execution 同一校验, 不吞)。"""
    data = project if project is not None else read_project_json(project_root)
    if project_execution(project_root, project=data) is None:
        return None
    value = data["execution"].get("subagent_max_wait")
    return None if value is None else float(value)


# AIPOS-F156 件①: 卡的执行方式(唯一判定)——只读 F143 执行方式声明(project_execution 规范化视图), 起草缺省「派不派 pi」与
# loop 等待 / 顾问下一动作按执行方式分流同读此处, 禁另判。
EXECUTION_MODE_PI = "pi"
# AIPOS-F157 件③: 顾问派子 agent 的执行方式值(config.schema project_json.execution.default_mode 值域; verbs.schema
# lybra_loop_status.next_action.by_execution_mode.modes 键)——等待目标为无工位子 agent 执行者时 loop_run_record.run_execution_mode 记此值
EXECUTION_MODE_SUBAGENT = "subagent"


def execution_routing_declaration() -> dict[str, Any]:
    """AIPOS-F301: config.schema project_json.schema.execution.schema.routing。缺 / 形不合 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError

    decl = execution_declaration()["schema"].get("routing")
    fields = decl.get("schema") if isinstance(decl, dict) else None
    classes = decl.get("classes") if isinstance(decl, dict) else None
    if (not isinstance(fields, dict) or not {"by_task_mode", "owner_ref"} <= set(fields)
            or not isinstance(classes, list) or not classes or not all(isinstance(c, str) and c for c in classes)):
        raise SchemaLoadError("config.schema.json project_json.schema.execution.schema.routing(schema {by_task_mode, owner_ref} / "
                              "classes)未声明齐")
    return decl


def _execution_routing_problems(raw: Any, *, pi_executor: str | None = None) -> list[str]:
    """AIPOS-F301: execution.routing 形与语义判定(config.schema project_json.execution.schema.routing): 缺 / null = 合规;
    否则须为 {by_task_mode: {<非审计 task_mode>: subagent|pi}, owner_ref: 非空单行且不含凭据}。audit 永不可覆盖; 路由到 pi 须声明 pi_executor。"""
    from tools.aipos_cli.harness_launch import READABLE_REF_HINT, credential_flagged
    from tools.aipos_cli.next_resolver import task_mode_is_audit
    from tools.schema_loader import get_enum_values

    decl = execution_routing_declaration()
    if raw is None:
        return []
    if not isinstance(raw, dict):
        return ["routing 须为 JSON 对象"]
    problems = [f"routing 未知键 {k}(可写键: {', '.join(decl['schema'])})" for k in raw if k not in decl["schema"]]
    allowed_modes = set(get_enum_values("task_mode"))
    allowed_classes = [str(c) for c in decl["classes"]]
    by_mode = raw.get("by_task_mode", {})
    if not isinstance(by_mode, dict):
        problems.append("routing.by_task_mode 须为 JSON 对象(键 = 非审计 task_mode, 值 = subagent|pi)")
    else:
        for mode, target in by_mode.items():
            if not isinstance(mode, str) or mode not in allowed_modes:
                problems.append(f"routing.by_task_mode 键 {mode!r} 不在 enums.schema task_mode 值域 {sorted(allowed_modes)}")
                continue
            if task_mode_is_audit(mode):
                problems.append(f"routing.by_task_mode 不得覆盖审计模式 {mode!r}(EXECUTION_ROUTING_AUDIT_FORBIDDEN: 审计恒为独立 pi 审计工位)")
                continue
            if not isinstance(target, str) or target not in allowed_classes:
                problems.append(f"routing.by_task_mode.{mode}={target!r} 不在允许的执行方类别 {allowed_classes}")
            elif target == EXECUTION_MODE_PI and not pi_executor:
                problems.append(f"routing.by_task_mode.{mode}={target!r} 须声明 pi_executor")
    ref = raw.get("owner_ref")
    if ref is not None and (not isinstance(ref, str) or not ref.strip() or "\n" in ref or "\r" in ref or credential_flagged(ref)):
        problems.append(f"routing.owner_ref 须为非空单行串且不含凭据字样, 实为 {ref!r}({READABLE_REF_HINT})")
    elif isinstance(by_mode, dict) and by_mode and ref is None:
        problems.append("routing.by_task_mode 非空时须声明 routing.owner_ref(非空单行串且不含凭据字样)")
    return problems


def project_execution_routing(project_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """AIPOS-F301: project.json execution.routing 的唯一读取口 → {by_task_mode, owner_ref};
    未声明 execution / 缺键 / null / by_task_mode 为空 = None(回落 F256 缺省推荐)。形不合 = ExecutionDeclarationError(经 project_execution 同一校验)。"""
    data = project if project is not None else read_project_json(project_root)
    if project_execution(project_root, project=data) is None:
        return None
    raw = data["execution"].get("routing")
    if raw is None:
        return None
    by_mode = raw.get("by_task_mode") or {}
    if not by_mode:
        return None
    return {"by_task_mode": {str(k): str(v).strip() for k, v in by_mode.items()},
            "owner_ref": str(raw["owner_ref"]).strip() if raw.get("owner_ref") is not None else None}


def execution_wants_pi(execution: dict[str, Any], card: dict[str, Any] | None, *, routing: dict[str, Any] | None = None) -> bool:
    """卡要派 pi 执行工位: harness=pi, 或未给 harness 而 assigned_to = 声明的 pi_executor(起草缺省与卡执行方式同一谓词)。
    AIPOS-F256 件① / AIPOS-F301: 卡稿既未给 harness 也未给 assigned_to 时:
      - 审计模式(pi_auditor)恒派 pi(不可被 routing 覆盖);
      - 若项目声明了 execution.routing 且对该 task_mode 有覆盖, 按 routing.by_task_mode[mode] == 'pi' 判定;
      - 否则回落 enums.schema task_mode.executor 缺省推荐(非代码 -> pi, 代码 -> subagent)。
    pi_allowed_task_modes 只作兼容读取, 不再改变路由。未知 task_mode = False(由分工判定拒, 不在此猜)。"""
    from tools.aipos_cli.next_resolver import task_mode_executor, task_mode_executor_declaration

    fm = card if isinstance(card, dict) else {}
    harness = str(fm.get("harness") or "").strip()
    assigned = str(fm.get("assigned_to") or "").strip()
    if harness == EXECUTION_MODE_PI or (not harness and bool(assigned) and assigned == execution.get("pi_executor")):
        return True
    if harness or assigned:
        return False
    mode = str(fm.get("task_mode") or "").strip()
    kind = task_mode_executor(mode)
    if kind is None:
        return False
    if kind == "pi_auditor":
        return True
    if isinstance(routing, dict):
        by_mode = routing.get("by_task_mode")
        if isinstance(by_mode, dict) and mode in by_mode:
            return str(by_mode[mode]).strip() == EXECUTION_MODE_PI
    return EXECUTION_MODE_SUBAGENT not in task_mode_executor_declaration()["kinds"][kind]["accepts"]


def card_execution_mode(execution: dict[str, Any] | None, card: dict[str, Any] | None, *, audit_card: bool = False,
                        routing: dict[str, Any] | None = None) -> str | None:
    """AIPOS-F156 件① / AIPOS-F301: 卡的执行方式。execution = project_execution 结果; 未声明(None)= None(行为不变, 调用方按原口径);
    审计卡(audit_card, 调用方经唯一判据 audit_derivation.is_audit_card 给出——本模块在 finalize 合并前预载闭包内, 不引入该依赖)= "pi"
    (审计恒为独立 pi 审计工位); 卡要 pi(execution_wants_pi, 可传入 routing)= "pi"; 其余 = 声明的 default_mode(值域 config.schema
    project_json.execution.default_mode, 如 subagent = 顾问派子 agent)。"""
    if execution is None:
        return None
    if audit_card or execution_wants_pi(execution, card, routing=routing):
        return EXECUTION_MODE_PI
    return str(execution["default_mode"])


# ---------------------------------------------------------------------------
# AIPOS-F169: pi 模型声明 project.json execution.pi_models(声明 config.schema project_json.schema.execution.schema.pi_models)。
# 唯一读取口 project_pi_models / pi_model_for_role(loop 拉起 / check-workstation / set-model 预演同读); 形校验并入 project_execution
# (execution 段同一校验, 写前预检与写后复核同走); 唯一写入口 enrollment.set_project_pi_model(`lybra project set-model`)。
# ---------------------------------------------------------------------------

def pi_models_declaration() -> dict[str, Any]:
    """config.schema project_json.schema.execution.schema.pi_models。缺 / 形不合 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError

    decl = execution_declaration()["schema"].get("pi_models")
    fields = decl.get("schema") if isinstance(decl, dict) else None
    roles = decl.get("roles") if isinstance(decl, dict) else None
    if (not isinstance(fields, dict) or not {"default", "by_role", "owner_ref"} <= set(fields)
            or not isinstance(roles, list) or not roles or not all(isinstance(r, str) and r for r in roles)
            or not all(isinstance(decl.get(k), str) and decl[k] for k in ("pi_default_label", "effect_note"))
            or not isinstance(decl.get("near_match_limit"), int) or decl["near_match_limit"] < 1):
        raise SchemaLoadError("config.schema.json project_json.schema.execution.schema.pi_models(schema {default, by_role, owner_ref} / "
                              "roles / pi_default_label / effect_note / near_match_limit)未声明齐")
    return decl


def pi_model_id_problem(value: Any) -> str:
    """模型标识 <provider>/<id> 的形判定(唯一实现): 空串 = 合规, 否则为问题描述。非空单行、无空白、不以 - 起首、不含花括号、
    斜杠两侧非空(id 本身可再含斜杠)。只判形, 是否已配置由 harness_launch.harness_model_catalog 判。"""
    if not isinstance(value, str) or not value.strip():
        return f"模型须为非空串 <provider>/<id>, 实为 {value!r}"
    text = value.strip()
    provider, _, ident = text.partition("/")
    if any(ch.isspace() for ch in text) or text.startswith("-") or "{" in text or "}" in text or not provider or not ident:
        return f"模型 {value!r} 须为 <provider>/<id>(无空白、不以 - 起首、不含花括号, 如 kiwiai/qwen3.7-plus)"
    return ""


def _pi_models_problems(raw: Any) -> list[str]:
    from tools.aipos_cli.harness_launch import credential_flagged

    decl = pi_models_declaration()
    if raw is None:
        return []
    if not isinstance(raw, dict):
        return ["pi_models 须为 JSON 对象"]
    problems = [f"pi_models 未知键 {k}(可写键: {', '.join(decl['schema'])})" for k in raw if k not in decl["schema"]]
    if raw.get("default") is not None and pi_model_id_problem(raw["default"]):
        problems.append(f"pi_models.default: {pi_model_id_problem(raw['default'])}")
    by_role = raw.get("by_role", {})
    if not isinstance(by_role, dict):
        problems.append("pi_models.by_role 须为 JSON 对象(键 = 角色)")
    else:
        for role, model in by_role.items():
            if role not in decl["roles"]:
                problems.append(f"pi_models.by_role 键 {role!r} 不在角色 {decl['roles']}")
            elif pi_model_id_problem(model):
                problems.append(f"pi_models.by_role.{role}: {pi_model_id_problem(model)}")
    ref = raw.get("owner_ref")
    if ref is not None and (not isinstance(ref, str) or not ref.strip() or "\n" in ref or "\r" in ref or credential_flagged(ref)):
        from tools.aipos_cli.harness_launch import READABLE_REF_HINT

        problems.append(f"pi_models.owner_ref 须为非空单行串且不含凭据字样, 实为 {ref!r}({READABLE_REF_HINT})")
    return problems


def project_pi_models(project_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """project.json execution.pi_models → {default, by_role, owner_ref}; execution 段或 pi_models 缺 = None(未声明, 拉起不传 --model)。
    形不合 = ExecutionDeclarationError(EXECUTION_DECLARATION_INVALID, 经 project_execution 同一校验); project.json 不可读 = 原异常上抛。只读。"""
    data = project if project is not None else read_project_json(project_root)
    if project_execution(project_root, project=data) is None:
        return None
    raw = data["execution"].get("pi_models")
    if raw is None:
        return None
    by_role = raw.get("by_role") or {}
    return {"default": str(raw["default"]).strip() if raw.get("default") is not None else None,
            "by_role": {str(k): str(v).strip() for k, v in by_role.items()},
            "owner_ref": str(raw["owner_ref"]).strip() if raw.get("owner_ref") is not None else None}


def pi_model_for_role(project_root: str | Path, role: str, *, project: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F169: 某角色(config.schema pi_models.roles)拉起 pi 时用的模型(唯一判定): by_role.<角色> > default > 未声明。
    返回 {model: <provider>/<id> | None(= 不传 --model, pi 自身缺省), source: 来源说明, role}。声明不合 = ExecutionDeclarationError 上抛。"""
    decl = pi_models_declaration()
    if role not in decl["roles"]:
        raise ExecutionDeclarationError("EXECUTION_DECLARATION_INVALID", [f"角色 {role!r} 不在 pi_models.roles {decl['roles']}"])
    models = project_pi_models(project_root, project=project)
    if models and models["by_role"].get(role):
        return {"model": models["by_role"][role], "source": f"execution.pi_models.by_role.{role}", "role": role}
    if models and models["default"]:
        return {"model": models["default"], "source": "execution.pi_models.default", "role": role}
    return {"model": None, "source": str(decl["pi_default_label"]), "role": role}


# ---------------------------------------------------------------------------
# AIPOS-F148 件②(gap #112): 交回「摘要来源」声明——缺省 transitions.schema artifact_ingest.return.summary_source,
# 项目覆盖 project.json return_summary_source(config.schema project_json.schema.return_summary_source)。
# 唯一读取口 return_summary_source / 唯一写入口 set_return_summary_source; 解析唯一 next_resolver.extract_return_summary_text。
# ---------------------------------------------------------------------------

class CharterAutoSyncError(ValueError):
    """AIPOS-F164: project.json charter_auto_sync 值非布尔(CHARTER_AUTO_SYNC_INVALID)。"""


def charter_auto_sync(governance_root: str | Path, *, project: dict[str, Any] | None = None) -> bool:
    """AIPOS-F164 件②: loop 拉起前章程不新鲜时是否先自动 sync 该工位(唯一读取口)。缺键 = 声明 default(config.schema
    project_json.schema.charter_auto_sync.default); 值非布尔 = CharterAutoSyncError(不猜); 声明缺 = SchemaLoadError(fail-closed);
    project.json 读不出 = 原异常上抛(不吞成缺省)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}).get(
        "charter_auto_sync")
    if not isinstance(decl, dict) or not isinstance(decl.get("default"), bool) \
            or not str((decl.get("reject_codes") or {}).get("CHARTER_AUTO_SYNC_INVALID") or "").strip():
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.charter_auto_sync"
                              "(布尔 default / reject_codes.CHARTER_AUTO_SYNC_INVALID)未声明齐")
    data = project if project is not None else read_project_json(governance_root)
    value = data.get("charter_auto_sync") if isinstance(data, dict) else None
    if value is None:
        return bool(decl["default"])
    if not isinstance(value, bool):
        raise CharterAutoSyncError(f"CHARTER_AUTO_SYNC_INVALID: project.json charter_auto_sync={value!r}: "
                                   f"{decl['reject_codes']['CHARTER_AUTO_SYNC_INVALID']}")
    return value


class LaunchResumeDeclarationError(ValueError):
    """AIPOS-F171B: project.json launch_resume_max 不合声明(LAUNCH_RESUME_MAX_INVALID; loop 不拉起, fail-closed)。"""


def launch_resume_max(governance_root: str | Path, *, project: dict[str, Any] | None = None) -> int:
    """AIPOS-F171B 件②: loop 拉起的 pi 半途停笔(exit 0 而产物未就绪)时同会话续接的最多次数(唯一读取口)。缺键 = 声明 default
    (config.schema project_json.schema.launch_resume_max.default); 值非 ≥0 整数 = LaunchResumeDeclarationError(不猜); 声明缺 =
    SchemaLoadError(fail-closed); project.json 读不出 = 原异常上抛(不吞成缺省)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}).get(
        "launch_resume_max")
    default = decl.get("default") if isinstance(decl, dict) else None
    why = str(((decl or {}).get("reject_codes") or {}).get("LAUNCH_RESUME_MAX_INVALID") or "").strip() if isinstance(decl, dict) else ""
    if not isinstance(default, int) or isinstance(default, bool) or default < 0 or not why:
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.launch_resume_max"
                              "(≥0 整数 default / reject_codes.LAUNCH_RESUME_MAX_INVALID)未声明齐")
    data = project if project is not None else read_project_json(governance_root)
    value = data.get("launch_resume_max") if isinstance(data, dict) else None
    if value is None:
        return int(default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise LaunchResumeDeclarationError(f"LAUNCH_RESUME_MAX_INVALID: project.json launch_resume_max={value!r}: {why}")
    return value


class RoadmapDriftThresholdError(ValueError):
    """AIPOS-F173: project.json roadmap_drift 段不合声明(ROADMAP_DRIFT_INVALID; 推导拒, 不猜成缺省)。"""


def roadmap_drift_thresholds(governance_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F173 件②: 路线图偏差阈值(唯一读取口)。键与缺省 = config.schema project_json.schema.roadmap_drift.schema(逐键 default);
    project.json 缺段 / 缺键 = 缺省; 未知键 / 值形不合 = RoadmapDriftThresholdError(点名); 声明缺 = SchemaLoadError(fail-closed);
    project.json 读不出 = 原异常上抛(不吞成缺省)。返回 {键: 值, "_source": {键: "project.json" | "default"}}。"""
    return declared_numeric_section(governance_root, "roadmap_drift", "ROADMAP_DRIFT_INVALID", RoadmapDriftThresholdError, project=project)


class GrantRequestDefaultsError(ValueError):
    """AIPOS-F180: project.json grant_request 段不合声明(GRANT_REQUEST_INVALID; 授权建议推导拒, 收件箱点名, 不猜成缺省)。"""


def project_grant_defaults(governance_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F180 件①: 授权请求建议的项目缺省(唯一读取口; 声明 config.schema project_json.schema.grant_request): {max_tasks, days, _source}。
    缺段 / 缺键 = 声明 default(行为不变); 未知键 / 值形不合 = GrantRequestDefaultsError(点名)。"""
    return declared_numeric_section(governance_root, "grant_request", "GRANT_REQUEST_INVALID", GrantRequestDefaultsError, project=project)


class LaneOverlapDeclarationError(ValueError):
    """AIPOS-F188: project.json lane_overlap 段不合声明(LANE_OVERLAP_INVALID; 提示不出、原文点名, 不猜成缺省)。"""


def lane_overlap_exemptions(governance_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F188 件③: 车道重叠提示的豁免路径前缀(唯一读取口; 声明 config.schema project_json.schema.lane_overlap)。
    返回 {exempt_path_prefixes: [...], source: "project.json" | "default"}。缺段 / 缺键 = 声明 default; 未知键 / 值形不合 =
    LaneOverlapDeclarationError(点名); 声明缺 = SchemaLoadError(fail-closed); project.json 读不出 = 原异常上抛。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}).get("lane_overlap")
    keys = (decl or {}).get("schema") if isinstance(decl, dict) else None
    spec = (keys or {}).get("exempt_path_prefixes") if isinstance(keys, dict) else None
    why = str(((decl or {}).get("reject_codes") or {}).get("LANE_OVERLAP_INVALID") or "").strip() if isinstance(decl, dict) else ""
    default = spec.get("default") if isinstance(spec, dict) else None
    if not why or not isinstance(default, list) or not all(isinstance(p, str) and p.strip() for p in default):
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.lane_overlap"
                              "(schema.exempt_path_prefixes.default 字符串列表 / reject_codes.LANE_OVERLAP_INVALID)未声明齐")
    data = project if project is not None else read_project_json(governance_root)
    raw = data.get("lane_overlap") if isinstance(data, dict) else None
    if raw is None:
        return {"exempt_path_prefixes": list(default), "source": "default"}
    if not isinstance(raw, dict):
        raise LaneOverlapDeclarationError(f"LANE_OVERLAP_INVALID: project.json lane_overlap={raw!r}: {why}")
    unknown = sorted(set(raw) - set(keys))
    value = raw.get("exempt_path_prefixes")
    if value is None and not unknown:
        return {"exempt_path_prefixes": list(default), "source": "default"}
    bad = value is not None and (not isinstance(value, list)
           or any(not isinstance(p, str) or not p.strip() or "\n" in p or p.startswith("/") or ".." in Path(p).parts for p in value))
    if unknown or bad:
        problems = [f"未知键 {k!r}(允许 {sorted(keys)})" for k in unknown] + ([f"exempt_path_prefixes={value!r}"] if bad else [])
        raise LaneOverlapDeclarationError(f"LANE_OVERLAP_INVALID: project.json lane_overlap: {'; '.join(problems)}({why})")
    return {"exempt_path_prefixes": [p.strip() for p in value], "source": "project.json"}


def declared_numeric_section(governance_root: str | Path, section: str, reject_code: str, error_cls: type[ValueError], *,
                             project: dict[str, Any] | None = None) -> dict[str, Any]:
    """project.json 数值键段的唯一读取实现(AIPOS-F173 roadmap_drift 原实现收口; AIPOS-F180 grant_request 同用)。键与缺省 =
    config.schema project_json.schema.<section>.schema(逐键 {type integer|number, default, minimum?, maximum?}); 缺段 / 缺键 = default;
    未知键 / 值形不合 = error_cls(reject_code 点名); 声明缺 = SchemaLoadError(fail-closed); project.json 读不出 = 原异常上抛。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}).get(section)
    keys = (decl or {}).get("schema") if isinstance(decl, dict) else None
    why = str(((decl or {}).get("reject_codes") or {}).get(reject_code) or "").strip() if isinstance(decl, dict) else ""
    if (not isinstance(keys, dict) or not keys or not why
            or any(not isinstance(k, dict) or k.get("type") not in ("integer", "number")
                   or not isinstance(k.get("default"), (int, float)) or isinstance(k.get("default"), bool) for k in keys.values())):
        raise SchemaLoadError(f"config.schema.json configuration_sources.project_json.schema.{section}"
                              f"(schema{{键: {{type integer|number, default}}}} / reject_codes.{reject_code})未声明齐")
    data = project if project is not None else read_project_json(governance_root)
    raw = data.get(section) if isinstance(data, dict) else None
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise error_cls(f"{reject_code}: project.json {section}={raw!r}: {why}")
    problems = [f"未知键 {k!r}(允许 {sorted(keys)})" for k in sorted(set(raw) - set(keys))]
    out: dict[str, Any] = {}
    source: dict[str, str] = {}
    for key, spec in keys.items():
        value = raw.get(key)
        if value is None:
            out[key], source[key] = spec["default"], "default"
            continue
        numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
        if spec["type"] == "integer" and not (numeric and isinstance(value, int)):
            problems.append(f"{key}={value!r} 须为 JSON 整数")
        elif not numeric:
            problems.append(f"{key}={value!r} 须为数")
        elif "minimum" in spec and value < spec["minimum"]:
            problems.append(f"{key}={value!r} 须 ≥ {spec['minimum']}")
        elif "maximum" in spec and value > spec["maximum"]:
            problems.append(f"{key}={value!r} 须 ≤ {spec['maximum']}")
        else:
            out[key], source[key] = value, "project.json"
    if problems:
        raise error_cls(f"{reject_code}: project.json {section}: {'; '.join(problems)}({why})")
    out["_source"] = source
    return out


RETURN_SUMMARY_SOURCE_KEYS = ("frontmatter_keys", "section_markers")


class ReturnSummarySourceError(ValueError):
    """return_summary_source 段不合声明(fail-closed)。code ∈ config.schema project_json.return_summary_source.reject_codes。"""

    def __init__(self, code: str, problems: list[str]):
        super().__init__(f"{code}: " + "; ".join(problems))
        self.code = code
        self.problems = list(problems)


def return_summary_source_default() -> dict[str, list[str]]:
    """transitions.schema artifact_ingest.return.summary_source 的缺省(两键均须为字符串列表; 缺 / 形不合 = SchemaLoadError)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = ((load_schema("transitions").get("artifact_ingest") or {}).get("return") or {}).get("summary_source")
    if not isinstance(decl, dict) or not all(
            isinstance(decl.get(k), list) and all(isinstance(v, str) and v.strip() for v in decl[k]) for k in RETURN_SUMMARY_SOURCE_KEYS) \
            or not (decl["frontmatter_keys"] or decl["section_markers"]):
        raise SchemaLoadError("transitions.schema.json artifact_ingest.return.summary_source(frontmatter_keys / section_markers "
                              "字符串列表, 至少一项)未声明齐")
    return {k: [str(v).strip() for v in decl[k]] for k in RETURN_SUMMARY_SOURCE_KEYS}


def _return_summary_source_decl() -> dict[str, Any]:
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}).get(
        "return_summary_source")
    if (not isinstance(decl, dict) or set((decl.get("schema") or {})) != set(RETURN_SUMMARY_SOURCE_KEYS)
            or not str((decl.get("reject_codes") or {}).get("RETURN_SUMMARY_SOURCE_INVALID") or "").strip()):
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.return_summary_source"
                              "(schema {frontmatter_keys, section_markers} / reject_codes.RETURN_SUMMARY_SOURCE_INVALID)未声明齐")
    return decl


def return_summary_source(governance_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F148 件②: 本项目 Return 的摘要来源(唯一读取口)→ {frontmatter_keys, section_markers, declared}。
    project.json return_summary_source 逐键覆盖 transitions 缺省; 缺段 = 缺省(declared=False, 行为不变)。
    形不合 = ReturnSummarySourceError(RETURN_SUMMARY_SOURCE_INVALID, 问题一次列全); project.json 读不出 = 原异常上抛(不吞成缺省)。
    project = 将写入的内容(update_project_json 写前预检)。"""
    decl = _return_summary_source_decl()
    source: dict[str, Any] = {**return_summary_source_default(), "declared": False}
    data = project if project is not None else read_project_json(governance_root)
    raw = data.get("return_summary_source") if isinstance(data, dict) else None
    if raw is None:
        return source
    problems: list[str] = []
    if not isinstance(raw, dict):
        raise ReturnSummarySourceError("RETURN_SUMMARY_SOURCE_INVALID", [f"return_summary_source 须为 JSON 对象: {decl['reject_codes']['RETURN_SUMMARY_SOURCE_INVALID']}"])
    problems += [f"未知键 {k}(可写键: {', '.join(RETURN_SUMMARY_SOURCE_KEYS)})" for k in raw if k not in RETURN_SUMMARY_SOURCE_KEYS]
    for key in RETURN_SUMMARY_SOURCE_KEYS:
        if key not in raw:
            continue
        value = raw[key]
        if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() or "\n" in v for v in value):
            problems.append(f"{key}={value!r} 须为非空单行字符串列表")
            continue
        source[key] = list(dict.fromkeys(v.strip() for v in value))
    if not problems and not (source["frontmatter_keys"] or source["section_markers"]):
        problems.append("frontmatter_keys 与 section_markers 都为空 = 无任何摘要来源")
    if problems:
        raise ReturnSummarySourceError("RETURN_SUMMARY_SOURCE_INVALID", problems)
    source["declared"] = True
    return source


def set_return_summary_source(project_root: str | Path, *, frontmatter_keys: list[str] | None = None,
                              section_markers: list[str] | None = None, dry_run: bool = True) -> dict[str, Any]:
    """AIPOS-F148 件②: `lybra project set-return-summary` 的唯一实现——整段写 project.json return_summary_source
    (只写给出的键; 未给的键 = 取 transitions 缺省)。两键都未给 = 拒(RETURN_SUMMARY_SOURCE_INVALID)。
    写入经 update_project_json(锁 + diff + 写前/写后经读取口 return_summary_source 复核; dry_run 缺省 = 预演零写入)。
    返回 {project_json, dry_run, changed, written, diff, return_summary_source(生效视图)}。"""
    section: dict[str, list[str]] = {}
    if frontmatter_keys:
        section["frontmatter_keys"] = list(frontmatter_keys)
    if section_markers:
        section["section_markers"] = list(section_markers)
    if not section:
        raise ReturnSummarySourceError("RETURN_SUMMARY_SOURCE_INVALID", ["至少给一个 --frontmatter-key 或 --section-marker"])

    def _mutate(data: dict[str, Any]) -> None:
        data["return_summary_source"] = section

    def _verify(root: Path, *, project: dict[str, Any] | None = None) -> None:
        return_summary_source(root, project=project)

    outcome = update_project_json(project_root, _mutate, verify=_verify, dry_run=dry_run)
    view = return_summary_source(project_root, project={"return_summary_source": section})
    return {**outcome, "return_summary_source": view}


# ---------------------------------------------------------------------------
# AIPOS-F325: Project-level gate profile (lean|strict). Single-source reader:
# project_gate_profile; writer: set_gate_profile (via update_project_json).
# ---------------------------------------------------------------------------

class GateProfileError(ValueError):
    """AIPOS-F325: project.json gate_profile value does not match declaration (fail-closed)."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _gate_profile_valid_modes() -> tuple[str, ...]:
    from tools.schema_loader import get_enum_values
    return tuple(get_enum_values("gate_profile_mode"))


GATE_PROFILE_VALID_MODES = _gate_profile_valid_modes()


def project_gate_profile(governance_root: str | Path, *, project: dict[str, Any] | None = None) -> dict[str, Any]:
    """AIPOS-F325: project-level gate profile (single-source reader). Returns {mode, owner_ref, updated_at, updated_by, source}.
    Missing section = declared default (lean, AIPOS-F333), source 'default'; unknown mode = GateProfileError(GATE_PROFILE_INVALID, fail-closed).
    project = pre-write verification content (set_gate_profile passes the proposed dict)."""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = (((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}).get("gate_profile")
    if not isinstance(decl, dict) or not isinstance(decl.get("schema"), dict):
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.gate_profile not declared")
    mode_enum = list((decl["schema"].get("mode") or {}).get("enum") or GATE_PROFILE_VALID_MODES)
    default_mode = str((decl["schema"].get("mode") or {}).get("default") or "strict")
    reject_code = str((decl.get("reject_codes") or {}).get("GATE_PROFILE_INVALID") or "GATE_PROFILE_INVALID")

    data = project if project is not None else read_project_json(governance_root)
    raw = data.get("gate_profile") if isinstance(data, dict) else None
    if raw is None:
        return {"mode": default_mode, "owner_ref": None, "updated_at": None, "updated_by": None, "source": "default"}
    if not isinstance(raw, dict):
        raise GateProfileError("GATE_PROFILE_INVALID", f"gate_profile must be a JSON object, got {type(raw).__name__}")
    mode = raw.get("mode")
    if mode is None:
        mode = default_mode
    if not isinstance(mode, str) or mode not in mode_enum:
        raise GateProfileError("GATE_PROFILE_INVALID",
                               f"gate_profile.mode={mode!r} not in {mode_enum}({reject_code})")
    return {
        "mode": str(mode),
        "owner_ref": raw.get("owner_ref"),
        "updated_at": raw.get("updated_at"),
        "updated_by": raw.get("updated_by"),
        "source": "project.json",
    }


def set_gate_profile(
    project_root: str | Path,
    *,
    profile: str,
    owner_ref: str,
    actor: str = "",
    dry_run: bool = True,
) -> dict[str, Any]:
    """AIPOS-F325: `lybra project set-gate-profile` single implementation. Writes project.json gate_profile section.
    profile must be in GATE_PROFILE_VALID_MODES; invalid = GateProfileError. dry_run default = preview zero writes.
    Returns {project_json, dry_run, changed, written, diff, gate_profile}.
    """
    from tools.aipos_cli.clock import utc_now, iso_z

    if profile not in GATE_PROFILE_VALID_MODES:
        raise GateProfileError("GATE_PROFILE_INVALID",
                               f"profile={profile!r} not in {GATE_PROFILE_VALID_MODES}")
    section: dict[str, Any] = {
        "mode": profile,
        "owner_ref": str(owner_ref).strip(),
        "updated_at": iso_z(utc_now()),
        "updated_by": str(actor).strip() or "unknown",
    }

    def _mutate(data: dict[str, Any]) -> None:
        data["gate_profile"] = section

    def _verify(root: Path, *, project: dict[str, Any] | None = None) -> None:
        project_gate_profile(root, project=project)

    outcome = update_project_json(project_root, _mutate, verify=_verify, dry_run=dry_run)
    view = project_gate_profile(project_root, project={"gate_profile": section})
    return {**outcome, "gate_profile": view}


def project_auto_bind_report_headers(
    governance_root: str | Path,
    *,
    project: dict[str, Any] | None = None,
) -> bool:
    """AIPOS-F299 (P2-1): Single-source reader for project.json auto_bind_report_headers.

    Unset = config.schema.json configuration_sources.project_json.schema.auto_bind_report_headers.default_by_gate_profile
    for the project's gate profile (AIPOS-F333). Non-boolean values in project.json fail closed with ValueError.
    """
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    decl = (
        (((load_schema("config", code_repo_schema_root()).get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {})
        .get("auto_bind_report_headers")
    )
    by_profile = decl.get("default_by_gate_profile") if isinstance(decl, dict) else None
    if not isinstance(by_profile, dict) or any(not isinstance(by_profile.get(m), bool) for m in GATE_PROFILE_VALID_MODES):
        raise SchemaLoadError(
            "config.schema.json configuration_sources.project_json.schema.auto_bind_report_headers.default_by_gate_profile not declared"
        )
    if project is not None:
        data = project
    else:
        data = read_project_json(governance_root)
    if not isinstance(data, dict) or data.get("auto_bind_report_headers") is None:
        return bool(by_profile[project_gate_profile(governance_root, project=data if isinstance(data, dict) else {})["mode"]])
    raw = data["auto_bind_report_headers"]
    if not isinstance(raw, bool):
        raise ValueError(f"project.json auto_bind_report_headers must be a boolean, got {type(raw).__name__}")
    return raw


# ---------------------------------------------------------------------------
# AIPOS-F127 件①: project 族写命令目标项目解析的唯一实现(声明 verbs.schema two_phase_protocol.project_json_writers
# .target_resolution)。序: 显式项目名 > --workspace-root / 当前目录所在治理根声明的 project.json#project > 拒;
# 禁回落 home 级活动项目(resolve_active_project 梯只给读路径用)。
# ---------------------------------------------------------------------------

class ProjectTargetError(ValueError):
    """写命令目标项目解析不出 / 冲突(fail-closed, project.json 不动)。code ∈ target_resolution.reject_codes。"""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _target_resolution_declaration() -> dict[str, Any]:
    """verbs.schema two_phase_protocol.project_json_writers.target_resolution(来源标注 + 拒因)。缺 = SchemaLoadError。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = ((load_schema("verbs").get("two_phase_protocol") or {}).get("project_json_writers") or {}).get("target_resolution")
    sources = decl.get("sources") if isinstance(decl, dict) else None
    codes = decl.get("reject_codes") if isinstance(decl, dict) else None
    if (not isinstance(sources, dict) or not all(isinstance(sources.get(k), str) and sources[k]
                                                 for k in ("explicit", "explicit_matches_root"))
            or not isinstance(codes, dict)
            or not all(isinstance(codes.get(k), str) and codes[k] for k in ("PROJECT_TARGET_UNRESOLVED", "PROJECT_TARGET_CONFLICT"))):
        raise SchemaLoadError("verbs.schema.json two_phase_protocol.project_json_writers.target_resolution(sources {explicit, "
                              "explicit_matches_root} / reject_codes {PROJECT_TARGET_UNRESOLVED, "
                              "PROJECT_TARGET_CONFLICT})未声明齐")
    return decl


def enclosing_governance_root(start: str | Path | None = None, *, established: bool = True) -> Path | None:
    """自 start(缺省 cwd)向上首个已建治理根(结构判据 has_workspace_queue(established=True): project.json + 声明的队列根)。
    established=False(AIPOS-F144 读命令): 向上首个有声明队列根的目录(含无 project.json 的存量队列根, 同原 AIPOS-226 梯
    「向上队列结构」一级)。无 = None。只看结构, 不读 env / 全局配置 / 活动项目。某级 project.json 坏 = 原异常上抛(声明坏了不猜)。
    调用方只有 resolve_governance_root(AIPOS-F144 唯一实现)。"""
    current = Path(start if start is not None else Path.cwd()).expanduser().resolve()
    if current.is_file():
        current = current.parent
    for candidate in [current, *current.parents]:
        if has_workspace_queue(candidate, established=established):
            return candidate
    return None


def resolve_project_write_target(
    home_root: str | Path | None,
    name: str | None = None,
    *,
    workspace_root: str | Path | None = None,
    start: str | Path | None = None,
) -> dict[str, Any]:
    """AIPOS-F127 件①: project 族写命令的目标项目(唯一实现)。返回 {project, project_root, project_json, source}。

    所在治理根 = workspace_root(显式, 须是已建治理根)或 start(缺省 cwd)向上首个已建治理根; 其声明 = project.json#project。
      - 给 name: 目标 = <home>/<name>(resolve_project_root, 未建 = PROJECT_NOT_ESTABLISHED 原样上抛);
        有所在治理根而其声明 ≠ name, 或 <home>/<name> 不是该根 = PROJECT_TARGET_CONFLICT(列出两者)。
      - 不给 name: 目标 = 所在治理根, 项目 = 其声明; 无所在治理根 / 未声明 project = PROJECT_TARGET_UNRESOLVED。
    从不读 home 级活动项目(LYBRA_ACTIVE_PROJECT / 全局 active_project / 单项目回落)。
    AIPOS-F144 件①: 「所在治理根」的定位委托 resolve_governance_root(读写共用唯一实现; established=True, declared_sources=False
    = 只认当场显式 --workspace-root 与所在目录, 不认进程环境变量 / 工位声明, 不开全局视图 —— 本函数原语义不变)。"""
    decl = _target_resolution_declaration()
    sources, codes = decl["sources"], decl["reject_codes"]
    clean = str(name).strip() if name is not None else ""
    explicit_root = workspace_root is not None and bool(str(workspace_root).strip())
    try:
        hit: dict[str, Any] | None = resolve_governance_root(workspace_root if explicit_root else None, start=start,
                                                             established=True, declared_sources=False)
    except ProjectTargetError as exc:
        if explicit_root:  # 显式给的根不是已建治理根 = 拒(带出该根与出口)
            located_label = governance_root_declaration()["sources"]["workspace_root"]
            raise ProjectTargetError("PROJECT_TARGET_UNRESOLVED",
                                     f"{located_label} {Path(str(workspace_root)).expanduser().resolve()} 不是已建治理根"
                                     f"(无 project.json 或声明的队列根)。{codes['PROJECT_TARGET_UNRESOLVED']}") from exc
        if not clean:  # 无项目名且定位不出(或环境变量 / 工位声明指向非治理根) = 拒, 原因原样带出
            raise ProjectTargetError("PROJECT_TARGET_UNRESOLVED", f"{exc.detail} {codes['PROJECT_TARGET_UNRESOLVED']}") from exc
        hit = None  # 显式项目名 → <home>/<name>
    located: Path | None = hit["project_root"] if hit else None
    located_source = hit["label"] if hit else ""
    declared: str | None = None
    if located is not None:
        try:
            declared = declared_project_id(located)
        except ValueError as exc:
            if not clean:
                raise ProjectTargetError("PROJECT_TARGET_UNRESOLVED", f"{exc}。{codes['PROJECT_TARGET_UNRESOLVED']}") from exc
            raise ProjectTargetError("PROJECT_TARGET_CONFLICT",
                                     f"显式项目名 {clean!r}; {located_source} {located} 的声明不可读({exc})。"
                                     f"{codes['PROJECT_TARGET_CONFLICT']}") from exc
    if clean:
        if home_root is None:
            raise ProjectTargetError("PROJECT_TARGET_UNRESOLVED", f"显式项目名 {clean!r} 需要 home 根定位 <home>/{clean}")
        intended = project_root_for(home_root, clean)
        if located is not None and (declared != clean or intended != located):
            raise ProjectTargetError(
                "PROJECT_TARGET_CONFLICT",
                f"显式项目名 {clean!r}(→ {intended}) ≠ {located_source} {located}(project.json#project={declared!r})。"
                f"{codes['PROJECT_TARGET_CONFLICT']}")
        root = resolve_project_root(home_root, clean)
        source = sources["explicit_matches_root"] if located is not None else sources["explicit"]
        return {"project": clean, "project_root": root, "project_json": project_json_path(root), "source": source}
    if located is None:
        here = Path(start if start is not None else Path.cwd()).expanduser().resolve()
        raise ProjectTargetError("PROJECT_TARGET_UNRESOLVED", f"当前目录 {here} 向上无已建治理根。{codes['PROJECT_TARGET_UNRESOLVED']}")
    return {"project": declared, "project_root": located, "project_json": project_json_path(located),
            "source": f"{located_source} {located}"}


# ---------------------------------------------------------------------------
# AIPOS-F144 件①: 治理根解析的唯一实现(读写共用)。F127 的 resolve_project_write_target 原自带「显式 --workspace-root / 所在治理根」
# 定位, 读类命令却走 AIPOS-226 优先级梯(向上找到 ~/.lybra/config.json 即进 home 模型 = 活动项目, 先于所在治理根)——非活动项目治理根下
# `lybra needs-owner --lane <本项目仓>` 读成活动项目。现把「定位治理根」抽到 resolve_governance_root: 写命令(F127)、CLI 全部命令薄壳
# (aipos_cli._find_repo_root_for_args)与 F88 命名入口 governance_workspace_root 都经它; 序与文案只声明在 verbs.schema
# governance_root_resolution 一处。
# ---------------------------------------------------------------------------

def governance_root_declaration() -> dict[str, Any]:
    """verbs.schema governance_root_resolution(参数注册 / 来源标注 / 首行模板 / 拒因的唯一声明)。缺 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = load_schema("verbs").get("governance_root_resolution")
    sources = decl.get("sources") if isinstance(decl, dict) else None
    codes = decl.get("reject_codes") if isinstance(decl, dict) else None
    lists_ok = isinstance(decl, dict) and all(
        isinstance(decl.get(key), list) and all(isinstance(item, str) and item.strip() for item in decl[key])
        for key in ("commands", "announce_commands", "global_view_commands"))
    if (not lists_ok or not all(isinstance(decl.get(k), str) and decl[k] for k in ("cli_flag", "help", "resolved_line", "unknown_project"))
            or not isinstance(sources, dict)
            or not all(isinstance(sources.get(k), str) and sources[k]
                       for k in ("workspace_root", "env", "cwd_root", "workstation", "active_project"))
            or not isinstance(codes, dict)
            or not all(isinstance(codes.get(k), str) and codes[k] for k in ("GOVERNANCE_ROOT_UNRESOLVED", "GOVERNANCE_ROOT_CONFLICT"))):
        raise SchemaLoadError("verbs.schema.json governance_root_resolution(cli_flag / help / resolved_line / unknown_project / commands / "
                              "announce_commands / global_view_commands / sources {workspace_root, env, cwd_root, workstation, "
                              "active_project} / reject_codes {GOVERNANCE_ROOT_UNRESOLVED, GOVERNANCE_ROOT_CONFLICT})未声明齐")
    return decl


def resolve_governance_root(
    workspace_root: str | Path | None = None,
    *,
    start: str | Path | None = None,
    env: dict[str, str] | None = None,
    established: bool = True,
    declared_sources: bool = True,
    allow_active_project: bool = False,
) -> dict[str, Any]:
    """AIPOS-F144 件①: 治理根解析唯一实现(读写共用)。返回 {project, project_root, source, label, kind, home_root}(label = 声明的
    来源文案; source = label + 根路径; project = project.json#project, 未声明 = None, 写命令自行拒; home_root = 仅第 5 级 home 模型
    命中时为 home 根, 其余 None —— AIPOS-F221 件①: 老解析口 resolve_workspace_context 委托本函数, 由此取 home_root)。

    序(高 → 低, 命中即停; 每级都以结构判据 has_workspace_queue 验证, 不看路径名):
      1. workspace_root: 显式 --workspace-root(全局或子命令级, CLI 薄壳已合并)                    kind=workspace_root
      2. [declared_sources] 环境变量 LYBRA_WORKSPACE_ROOT(唯一读取口 workspace_root_from_env)   kind=env
      3. 自 start(缺省 cwd)向上首个治理根(enclosing_governance_root)                            kind=cwd_root
      4. [declared_sources] 自 start 向上首个工位 .lybra/connection.json 声明的治理根             kind=workstation
      5. 仅 allow_active_project(命令声明为全局视图 / 老解析口 resolve_workspace_context)且以上都无: AIPOS-226 home 模型
         (_home_model_context; 向上查找不认全局 ~/.lybra/config.json 为工作区内配置, AIPOS-F221)         kind=active_project
      6. 拒: ProjectTargetError(GOVERNANCE_ROOT_UNRESOLVED, 出口 = cd 到治理根或加 --workspace-root)
    当前目录在某治理根内时第 3 级先于 home 模型 —— 绝不回落活动项目(原 AIPOS-226 梯自 cwd 向上先撞 ~/.lybra/config.json
    即进 home 模型, 是 F144 病理)。established: 治理根是否须带 project.json(写命令 True = 已建治理根; 读命令 False 兼容
    无 project.json 的存量队列根, 同原梯「向上队列结构」一级)。declared_sources: 是否认进程环境变量 / 工位声明这两种非当场
    显式来源(读命令 True, 与原梯一致; 写命令 False = F127 原语义: 目标只由调用者当场指明或所在目录给出)。"""
    decl = governance_root_declaration()
    sources, codes = decl["sources"], decl["reject_codes"]
    source_env = env if env is not None else os.environ

    def _hit(root: Path, kind: str, label: str) -> dict[str, Any]:
        try:
            project: str | None = declared_project_id(root)
        except ValueError:
            project = None
        return {"project": project, "project_root": root, "source": f"{label} {root}", "label": label, "kind": kind, "home_root": None}

    def _checked(raw: str | Path, kind: str, label: str) -> dict[str, Any]:
        root = Path(raw).expanduser().resolve()
        if not has_workspace_queue(root, established=established):
            need = "project.json + 声明的队列根" if established else "声明的队列根"
            raise ProjectTargetError("GOVERNANCE_ROOT_UNRESOLVED",
                                     f"{label} {root} 不是治理根(无 {need})。{codes['GOVERNANCE_ROOT_UNRESOLVED']}")
        return _hit(root, kind, label)

    if workspace_root is not None and str(workspace_root).strip():
        return _checked(workspace_root, "workspace_root", sources["workspace_root"])
    if declared_sources:
        raw_env, env_name = workspace_root_from_env(source_env)
        if raw_env:
            return _checked(raw_env, "env", sources["env"].format(env=env_name))
    located = enclosing_governance_root(start, established=established)
    if located is not None:
        return _hit(located, "cwd_root", sources["cwd_root"])
    start_path = Path(start).expanduser() if start is not None else None
    if declared_sources:
        declared = _declared_root_from_connection(start_path)
        if declared is not None:
            return _checked(declared, "workstation", sources["workstation"])
    here = Path(start if start is not None else Path.cwd()).expanduser().resolve()
    if allow_active_project:
        try:
            # AIPOS-F221 件①: home 模型拆为 _home_model_context(原 resolve_workspace_context 梯尾段; 后者现委托本函数, 防递归)
            root, home_root = _home_model_context(start_path, source_env)
        except (FileNotFoundError, ValueError) as exc:
            raise ProjectTargetError("GOVERNANCE_ROOT_UNRESOLVED",
                                     f"当前目录 {here} 不在任何已建治理根内, 全局视图也解析不出({exc})。"
                                     f"{codes['GOVERNANCE_ROOT_UNRESOLVED']}") from exc
        return {**_hit(root, "active_project", sources["active_project"]), "home_root": home_root}
    tried = "显式 --workspace-root / 环境变量 / 工位声明" if declared_sources else "显式 --workspace-root"
    raise ProjectTargetError("GOVERNANCE_ROOT_UNRESOLVED",
                             f"当前目录 {here} 不在任何已建治理根内(向上无 project.json + 队列根), 也无{tried}。"
                             f"{codes['GOVERNANCE_ROOT_UNRESOLVED']}")


def lybra_command_prefix(governance_root: str | Path) -> str:
    """AIPOS-F215 件③(F208 P2-7: `lybra --workspace-root X` 前缀原在 validation_root / next_resolver / run_long / post_merge_regression
    各处手拼, 引号口径不一): 指定治理根的命令前缀唯一渲染(全局 `--workspace-root`, 与子命令级同义见 merge_workspace_root_flags);
    路径经 shlex 引号(普通路径原样)。调用方在其后接子命令与参数。"""
    import shlex

    return f"lybra --workspace-root {shlex.quote(str(governance_root))}"


def merge_workspace_root_flags(global_value: str | Path | None, sub_value: str | Path | None) -> str | Path | None:
    """AIPOS-F144 件②: 全局 `lybra --workspace-root X <命令>` 与子命令级 `<命令> --workspace-root X` 同义: 只给一处 = 用它;
    两处都给且解析为同一路径 = 用它; 指向不同治理根 = ProjectTargetError(GOVERNANCE_ROOT_CONFLICT, 两者列出)。"""
    given = [v for v in (sub_value, global_value) if v is not None and str(v).strip()]
    if len(given) == 2 and Path(given[0]).expanduser().resolve() != Path(given[1]).expanduser().resolve():
        codes = governance_root_declaration()["reject_codes"]
        raise ProjectTargetError("GOVERNANCE_ROOT_CONFLICT",
                                 f"全局 --workspace-root {global_value} ≠ 子命令级 --workspace-root {sub_value}。"
                                 f"{codes['GOVERNANCE_ROOT_CONFLICT']}")
    return given[0] if given else None


def attach_workspace_root_flags(root_parser: Any) -> None:
    """AIPOS-F144 件②: 子命令级 --workspace-root 的唯一注册口——给 verbs.schema governance_root_resolution.commands 所列命令
    (空格分隔的子命令路径)挂 --workspace-root(dest=workspace_root, 缺省 SUPPRESS: 父子命令都挂时不互相覆盖, 读取方一律 getattr),
    并记下命令路径(dest=governance_root_command, 供首行标注判定)。路径找不到 / 该命令已自带同名参数 = SchemaLoadError(fail-closed)。
    子命令定位与 --verbose 挂载共用 cli_self_describe.subcommand_parser(唯一遍历实现)。"""
    import argparse

    from tools.aipos_cli.cli_self_describe import subcommand_parser
    from tools.schema_loader import SchemaLoadError

    decl = governance_root_declaration()
    flag = str(decl["cli_flag"])
    label = "verbs.schema governance_root_resolution.commands"
    for path in decl["commands"]:
        parser = subcommand_parser(root_parser, path, label=label)
        if any(flag in a.option_strings for a in parser._actions):
            raise SchemaLoadError(f"{label}: 命令 {path!r} 已自带 {flag}(子命令级参数须只经本注册口)")
        parser.add_argument(flag, dest="workspace_root", default=argparse.SUPPRESS, metavar=str(decl.get("metavar") or "ROOT"),
                            help=str(decl["help"]))
        parser.set_defaults(governance_root_command=str(path))


# ---------------------------------------------------------------------------
# AIPOS-F127 件③: project.json 顶层说明键(phase / note)写入口 `lybra project set-meta`。
# 旗标 → 键登记在 verbs.schema project_json_writers.meta.keys; 键的形只在 config.schema project_json.schema 声明(未声明 = 拒)。
# ---------------------------------------------------------------------------

class ProjectMetaError(ValueError):
    """set-meta 的键/值不合声明(fail-closed, project.json 不动)。code ∈ verbs.schema project_json_writers.meta.reject_codes。"""

    def __init__(self, code: str, problems: list[str]):
        super().__init__(f"{code}: " + "; ".join(problems))
        self.code = code
        self.problems = list(problems)


def project_meta_declaration() -> dict[str, Any]:
    """verbs.schema two_phase_protocol.project_json_writers.meta(keys {project.json 键: CLI 旗标} + reject_codes)。缺 = SchemaLoadError。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    decl = ((load_schema("verbs").get("two_phase_protocol") or {}).get("project_json_writers") or {}).get("meta")
    keys = decl.get("keys") if isinstance(decl, dict) else None
    codes = decl.get("reject_codes") if isinstance(decl, dict) else None
    if (not isinstance(keys, dict) or not keys or not all(isinstance(k, str) and isinstance(v, str) and v.startswith("--")
                                                         for k, v in keys.items())
            or not isinstance(codes, dict)
            or not all(isinstance(codes.get(k), str) and codes[k]
                       for k in ("META_KEY_UNDECLARED", "META_VALUE_INVALID", "META_NOTHING_TO_SET"))):
        raise SchemaLoadError("verbs.schema.json two_phase_protocol.project_json_writers.meta(keys {键: --旗标} / reject_codes "
                              "{META_KEY_UNDECLARED, META_VALUE_INVALID, META_NOTHING_TO_SET})未声明齐")
    return decl


def declared_meta_keys() -> dict[str, dict[str, Any]]:
    """set-meta 当前可写的键 = meta.keys 登记 ∩ config.schema project_json.schema 已声明(未退役)的键 → 其声明。
    唯一判定(set_project_meta 校验与接入向导是否给出 set-meta 命令同读此处)。"""
    from tools.schema_loader import load_schema

    declared = ((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}
    return {key: declared[key] for key in project_meta_declaration()["keys"]
            if isinstance(declared.get(key), dict) and not declared[key].get("retired")}


def set_project_meta(project_root: str | Path, values: dict[str, str | None], *, dry_run: bool = True) -> dict[str, Any]:
    """AIPOS-F127 件③: `lybra project set-meta` 的唯一实现——写 project.json 顶层说明键(只改给出的键, 其余原样保留)。

    values = {project.json 键: 值}(值 None = 本次不改该键)。键须在 meta.keys 登记且在 config.schema project_json.schema 声明
    (未声明 / 已退役 = META_KEY_UNDECLARED); 值按声明经 _coerce_paths_value 同一转值规则(非空单行串, enum 在值域)。问题一次列全,
    任一不合 = 整批不写。写入经 update_project_json(锁 + diff; dry_run 缺省 = 预演零写入)。
    返回 {project_json, dry_run, changed, written, changes:[{key, before, after}], diff}。"""
    codes = project_meta_declaration()["reject_codes"]
    given = {str(k): v for k, v in values.items() if v is not None}
    if not given:
        raise ProjectMetaError("META_NOTHING_TO_SET", [codes["META_NOTHING_TO_SET"]])
    declared = declared_meta_keys()
    undeclared = [key for key in given if key not in declared]
    if undeclared:
        raise ProjectMetaError("META_KEY_UNDECLARED", [f"{key}: {codes['META_KEY_UNDECLARED']}" for key in undeclared])
    problems: list[str] = []
    clean: dict[str, Any] = {}
    for key, raw in given.items():
        value, problem = _coerce_paths_value(key, str(raw), declared[key])
        if problem:
            problems.append(f"{problem}({codes['META_VALUE_INVALID']})")
        else:
            clean[key] = value
    if problems:
        raise ProjectMetaError("META_VALUE_INVALID", problems)
    path = project_json_path(project_root)
    changes: list[dict[str, Any]] = []

    def _mutate(data: dict[str, Any]) -> None:
        for key, value in clean.items():
            changes.append({"key": key, "before": data.get(key), "after": value})
            data[key] = value

    outcome = update_project_json(project_root, _mutate, dry_run=dry_run)
    return {"project_json": str(path), "dry_run": dry_run, "written": outcome["written"], "changed": outcome["changed"],
            "changes": changes, "diff": outcome["diff"]}


def upgrade_fill_defaults() -> dict[str, Any]:
    """AIPOS-F176 件①: config.schema project_json.schema 里声明 upgrade_fill=true 的键 → 其字面量 default(唯一判定)。
    upgrade_fill 键缺 default / 用 default_from / 已退役 = SchemaLoadError(fail-closed)。"""
    import copy

    from tools.schema_loader import SchemaLoadError, load_schema

    declared = ((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}
    out: dict[str, Any] = {}
    for key, spec in declared.items():
        if not isinstance(spec, dict) or not spec.get("upgrade_fill"):
            continue
        if "default" not in spec or "default_from" in spec or spec.get("retired"):
            raise SchemaLoadError(f"config.schema.json project_json.schema.{key}: upgrade_fill=true 须有字面量 default(且非 default_from / 未退役)")
        out[key] = copy.deepcopy(spec["default"])
    return out


def fill_project_json_defaults(project_root: str | Path, *, dry_run: bool = True) -> dict[str, Any]:
    """AIPOS-F176 件①: 配置缺省补齐——project.json 缺 upgrade_fill 键时写入其声明 default(已有的键一律不动, 取值不合也不改,
    由各键读取口照旧报错)。写入经 update_project_json 唯一写路径(锁 + diff; dry_run 缺省 = 预演零写入; 写后复核盘上值 = 声明 default,
    不合 = 还原原文上抛)。返回 {project_json, dry_run, changed, written, diff, filled: [{key, value}], present: [键…]}。"""
    defaults = upgrade_fill_defaults()
    filled: list[dict[str, Any]] = []
    present: list[str] = []

    def _mutate(data: dict[str, Any]) -> None:
        filled.clear()
        present.clear()
        for key, value in defaults.items():
            if key in data:
                present.append(key)
            else:
                data[key] = value
                filled.append({"key": key, "value": value})

    def _verify(root: Path, *, project: dict[str, Any] | None = None) -> None:
        data = project if project is not None else read_project_json(root)
        wrong = [item["key"] for item in filled if data.get(item["key"]) != item["value"]]
        if wrong:
            raise ValueError(f"{project_json_path(root)} 补齐后复核不合: {wrong} 不等于声明 default")

    outcome = update_project_json(project_root, _mutate, verify=_verify, dry_run=dry_run)
    return {**outcome, "filled": list(filled), "present": list(present)}


def project_status(governance_root: str | Path) -> str:
    """AIPOS-F170 件②: project.json status 的唯一读取口(声明 config.schema project_json.status: enum + default)。
    缺键 = 声明 default(active, 行为不变); 值不在 enum / project.json 读不出 = ValueError(调用方点名, 不猜成暂停)。"""
    from tools.schema_loader import SchemaLoadError, load_schema

    spec = (((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}).get("status")
    enum = [str(v) for v in (spec or {}).get("enum") or []] if isinstance(spec, dict) else []
    default = str((spec or {}).get("default") or "") if isinstance(spec, dict) else ""
    if not enum or default not in enum:
        raise SchemaLoadError("config.schema.json configuration_sources.project_json.schema.status 须声明 enum 与在值域内的 default")
    data = read_project_json(Path(governance_root))
    raw = data.get("status") if isinstance(data, dict) else None
    if raw is None:
        return default
    if str(raw) not in enum:
        raise ValueError(f"{project_json_path(governance_root)} status={raw!r} 不在声明值域 {enum}")
    return str(raw)


def project_status_visibility() -> dict[str, tuple[str, ...]]:
    """AIPOS-F181 item 3: which project statuses are hidden by default (declaration config.schema project_json.status
    inbox_hidden / board_hidden, both subsets of its enum; missing or out of range = SchemaLoadError, fail-closed).
    Returns {"inbox_hidden": (...), "board_hidden": (...)}; the Owner inbox (CLI + board) and the board pages read only this."""
    from tools.schema_loader import SchemaLoadError, load_schema

    spec = (((load_schema("config").get("configuration_sources") or {}).get("project_json") or {}).get("schema") or {}).get("status")
    enum = [str(v) for v in (spec or {}).get("enum") or []] if isinstance(spec, dict) else []
    out: dict[str, tuple[str, ...]] = {}
    for key in ("inbox_hidden", "board_hidden"):
        values = spec.get(key) if isinstance(spec, dict) else None
        if not isinstance(values, list) or not all(isinstance(v, str) and v in enum for v in values):
            raise SchemaLoadError(f"config.schema.json configuration_sources.project_json.schema.status.{key} 须为 enum {enum} 的子集")
        out[key] = tuple(values)
    return out


# ---------------------------------------------------------------------------
# AIPOS-F122 件①: 存量冻结清单落点声明(project.json legacy_baseline; 声明表 config.schema
# configuration_sources.project_json.schema.legacy_baseline)。唯一读取口 project_legacy_baseline / 唯一写入口 set_project_legacy_baseline。
# ---------------------------------------------------------------------------

def project_legacy_baseline(governance_root: str | Path) -> dict[str, Path] | None:
    """project.json legacy_baseline 段 → {manifest_dir: 绝对 Path}; 缺段 = None(无冻结, 行为不变)。
    形不合(非对象 / manifest_dir 空或非串 / 解析后不在治理根内)或 project.json 读不出 = LegacyBaselineError(LEGACY_BASELINE_INVALID;
    读不出不吞成「未声明」——冻结判定不可得即 fail-closed)。只读。"""
    from tools.aipos_cli.legacy_baseline import LEGACY_BASELINE_INVALID, LegacyBaselineError, declaration

    declaration()  # 声明缺 = SchemaLoadError(fail-closed)
    root = Path(governance_root)
    try:
        project = read_project_json(root)
    except (OSError, ValueError) as exc:
        raise LegacyBaselineError(LEGACY_BASELINE_INVALID, f"{project_json_path(root)} 读不出, 冻结判定不可得: {exc}") from exc
    raw = project.get("legacy_baseline") if isinstance(project, dict) else None
    if raw is None:
        return None
    where = f"{project_json_path(root)} legacy_baseline"
    if not isinstance(raw, dict):
        raise LegacyBaselineError(LEGACY_BASELINE_INVALID, f"{where} 须为 JSON 对象 {{manifest_dir: <相对治理根路径>}}")
    value = raw.get("manifest_dir")
    if not isinstance(value, str) or not value.strip():
        raise LegacyBaselineError(LEGACY_BASELINE_INVALID, f"{where}.manifest_dir 须为非空串")
    path = Path(value.strip()).expanduser()
    path = path if path.is_absolute() else root / path
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise LegacyBaselineError(LEGACY_BASELINE_INVALID, f"{where}.manifest_dir={value!r} 不在治理根 {root} 内") from exc
    return {"manifest_dir": path}


def set_project_legacy_baseline(governance_root: str | Path, manifest_dir: str) -> dict[str, Any]:
    """写 project.json legacy_baseline.manifest_dir(其余键原样保留); 写后经 project_legacy_baseline 校验, 不合 = 还原原文并抛。"""
    root = Path(governance_root)
    path = project_json_path(root)
    if not path.is_file():
        raise FileNotFoundError(f"{path} 不存在(项目未建)")
    original = path.read_text(encoding="utf-8")
    data = json.loads(original)
    if not isinstance(data, dict):
        raise ValueError(f"{path} 不是 JSON 对象")
    data["legacy_baseline"] = {"manifest_dir": str(manifest_dir)}
    path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        declared = project_legacy_baseline(root)
    except ValueError:
        path.write_text(original, encoding="utf-8")
        raise
    return {"project_json": str(path), "manifest_dir": str(declared["manifest_dir"]) if declared else None}


# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation
check_direct_invocation(__name__)
