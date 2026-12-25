"""AIPOS-F334 — 统一文件目录标准的唯一推导入口: 看卡号(与用途)就知道文件在哪, 看路径就知道它是不是在该在的地方。

- 标准 = config.schema governance_structure.file_layout(目录名只在那里写一次); 治理类目录 = governance_structure.paths。
- 是否采用 = project.json file_layout.adopted_at。采用之后新建的卡用标准位置; 之前的卡、未采用的项目按 project.json paths 与旧名字
  (legacy_dir), 一直可读可审可结案。同一张卡只有一套位置, 判定 follows_standard。
- 本模块只推导与识别; 会动文件的只有 restore_report(交回入门时把放错的报告归位)。
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from tools.aipos_cli.clock import as_utc, card_created_at

#: project_paths 里按卡分目录的三个键(采用标准后都 = 标准卡目录根)
CARD_ROOT_KEYS = ("return_root", "verdict_root", "task_cards_root")
_WHERE = "config.schema.json governance_structure.file_layout"
MISPLACED_CODE = "FILE_MISPLACED"
#: 出卡时刻不变 = 判过一次就不再查队列: {(治理根, 采用时刻, 卡号): 是否新卡}
_DATED: dict[tuple[str, str, str], bool] = {}


# ---------------------------------------------------------------------------
# 声明与文案
# ---------------------------------------------------------------------------

def declaration() -> dict[str, Any]:
    """标准声明唯一读取口(缺 / 形不合 = SchemaLoadError)。"""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    decl = ((load_schema("config", code_repo_schema_root()).get("governance_structure") or {}).get("file_layout"))
    kinds = decl.get("kinds") if isinstance(decl, dict) else None
    if (not isinstance(kinds, dict) or "{project}" not in str(decl.get("work_root") or "") or not decl.get("advisor_dir")
            or decl.get("card_root_from") not in CARD_ROOT_KEYS
            or any(k.get("scope") not in ("card", "work", "project") or not isinstance(k.get("path_key" if k["scope"] == "project" else "dir"), str)
                   for k in kinds.values())):
        raise SchemaLoadError(f"{_WHERE} is missing or malformed")
    return decl


def text(key: str, /, **values: Any) -> str:
    from tools.aipos_cli.i18n import block_localize

    return block_localize(declaration()["texts"], key, values, where=f"{_WHERE}.texts")


def _dirs(scope: str, *, legacy: bool = False) -> dict[str, str]:
    """{用途: 目录名}; legacy = 采用标准前的名字。"""
    return {name: str(k.get("legacy_dir", k["dir"]) if legacy else k["dir"]) for name, k in declaration()["kinds"].items() if k["scope"] == scope}


# ---------------------------------------------------------------------------
# 项目是否采用
# ---------------------------------------------------------------------------

def adopted_at(project: dict[str, Any]) -> str | None:
    """project.json 内容 → 采用时刻原文; 未采用 = None; 写坏 = ValueError。"""
    raw = project.get("file_layout")
    if raw is None:
        return None
    value = raw.get("adopted_at") if isinstance(raw, dict) else None
    if as_utc(value) is None:
        raise ValueError(f"project.json file_layout.adopted_at = {value!r}")
    return str(value)


def apply_to_paths(root: Path, project: dict[str, Any], paths: dict[str, Any]) -> dict[str, Any]:
    """workspace_config.project_paths 的收尾: 已采用 = 按卡分的落点一律标准值, 原声明值留在 previous(旧卡用)。未采用 = 原样。"""
    since = adopted_at(project)
    if since is None:
        return paths
    standard = root / standard_card_root()
    name = str(project.get("project") or "")
    previous = {key: paths[key] for key in (*CARD_ROOT_KEYS, "scratch_root")}
    registered = as_utc(project.get("registered_at"))
    from_start = registered is not None and as_utc(since) <= registered and not any(paths["declared"].get(key) for key in previous)
    return {**paths, **{key: standard for key in CARD_ROOT_KEYS}, "scratch_root": work_root(name) if name else paths["scratch_root"],
            "adopted_at": since, "adopted_from_start": from_start, "previous": previous}


def legacy_only_note(paths: dict[str, Any], keys: list[str]) -> list[str]:
    """已采用标准的项目改这些落点键 = 只影响旧卡, 说明一句。"""
    moot = [k for k in keys if k in (paths.get("previous") or {})]
    return [text("set_paths_unused", keys=", ".join(moot))] if moot else []


def standard_card_root() -> str:
    """治理根内放卡目录的那个目录名(相对治理根)。"""
    from tools.aipos_cli.workspace_config import _project_paths_declaration

    return str(_project_paths_declaration()[declaration()["card_root_from"]]["default"])


def _paths(governance_root: Path) -> dict[str, Any]:
    from tools.aipos_cli.workspace_config import project_paths

    return project_paths(governance_root)


def follows_standard(governance_root: str | Path, task_id: str) -> bool:
    """这张卡是否用标准位置: 出卡时刻不早于采用时刻 = 是; 早于 = 否; 没有出卡时刻或卡不在队列 = 看文件已经在哪边。"""
    from tools.aipos_cli.task_loader import request_memo

    gov = Path(governance_root)
    paths = _paths(gov)
    if not paths.get("adopted_at"):
        return False
    if paths["adopted_from_start"]:
        return True
    key = (str(gov), str(paths["adopted_at"]), str(task_id))
    if key in _DATED:
        return _DATED[key]
    created = request_memo(("file_layout._created", str(gov), str(task_id)), lambda: _created(gov, task_id))
    if created is not None:
        _DATED[key] = created >= as_utc(paths["adopted_at"])
        return _DATED[key]
    standard = Path(paths[declaration()["card_root_from"]]) / task_id
    legacy = [Path(paths["previous"][k]) / task_id for k in CARD_ROOT_KEYS]
    if any(d.is_dir() for d in legacy if d != standard) and not standard.is_dir():
        return False
    names = _dirs("card", legacy=True)
    return not any((standard / names[k]).is_dir() for k, name in _dirs("card").items() if name != names[k])


def _created(gov: Path, task_id: str) -> datetime | None:
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter
    from tools.aipos_cli.task_loader import AmbiguousTaskCard, find_task_card

    try:
        path, _state = find_task_card(gov, task_id)
        return card_created_at(require_frontmatter(path)[0]) if path else None
    except (AmbiguousTaskCard, FrontmatterReadError, OSError):
        return None


# ---------------------------------------------------------------------------
# 治理根内: 卡目录与治理文件
# ---------------------------------------------------------------------------

def card_dir(governance_root: str | Path, task_id: str, key: str = "return_root") -> Path:
    """这张卡在治理根内的目录(key 只对旧卡有区别: 旧项目可以把交回 / 审计 / 台账分在三处)。"""
    gov = Path(governance_root)
    paths = _paths(gov)
    old = paths.get("previous") if not follows_standard(gov, task_id) else None
    return Path((old or paths)[key]) / task_id


def card_file_dir(card_directory: Path, kind: str, *, standard: bool) -> Path:
    """已知卡目录时某类文件的目录。"""
    name = _dirs("card", legacy=not standard)[kind]
    return card_directory / name if name else card_directory


def machine_log_globs() -> list[str]:
    """机器写的日志目录(git pathspec glob; 清理临时目录时不算引用)。"""
    return [f"**/{standard_card_root()}/*/{_dirs('card')['logs']}/**", f"**/{_dirs('card', legacy=True)['logs']}/**"]


def card_roots(governance_root: str | Path, keys: tuple[str, ...] = CARD_ROOT_KEYS) -> list[tuple[str, Path]]:
    """卡目录可能在的全部根 [(键, 根)]: 标准 / 声明的在前, 采用标准之前的在后; 同一个根只出一次。"""
    paths = _paths(Path(governance_root))
    out: dict[Path, str] = {}
    for source in (paths, paths.get("previous") or {}):
        for key in keys:
            if source.get(key) is not None:
                out.setdefault(Path(source[key]), key)
    return [(key, root) for root, key in out.items()]


def layout_values(governance_root: str | Path) -> dict[str, str]:
    """章程用的本项目具体位置(卡号留占位): 已采用 = 标准, 未采用 = 现行位置。治理文档目录相对治理根。"""
    gov = Path(governance_root)
    paths = _paths(gov)
    standard = bool(paths.get("adopted_at"))
    own, audit = Path(paths["return_root"]) / "<卡ID>", Path(paths["verdict_root"]) / "<审计卡ID>"
    work = str(work_root(project_name(gov))) if standard else str(legacy_scratch_root(gov)[0])
    return {"evidence_dir": str(card_file_dir(own, "evidence", standard=standard)),
            "card_logs_dir": str(card_file_dir(own, "logs", standard=standard)),
            "run_evidence_dir": str(card_file_dir(audit, "run_evidence", standard=standard)),
            "deliverables_dir": governance_dir(gov, "deliverable", "<卡ID>").relative_to(gov).as_posix(), "work_root": work,
            **{f"{kind}_dir": governance_dir(gov, kind).relative_to(gov).as_posix() for kind in ("decision", "research", "handoff")}}


def governance_dir(governance_root: str | Path, kind: str, task_id: str | None = None) -> Path:
    """决策 / 研究 / 交接 / 对外交付物的目录(交付物按卡号分)。"""
    from tools.schema_loader import get_governance_path

    spec = declaration()["kinds"][kind]
    base = Path(governance_root) / str(get_governance_path(spec["path_key"])["path"]).strip("/")
    if not spec.get("per_card"):
        return base
    if not task_id:
        raise ValueError(text("need_card", kind=kind))
    return base / task_id


# ---------------------------------------------------------------------------
# 工作根: 每台主机每个项目一个
# ---------------------------------------------------------------------------

def _work_rel(project: str) -> str:
    if not project or "/" in project:
        raise ValueError(f"project.json project = {project!r}")
    return str(declaration()["work_root"]).format(project=project)


def work_root_rel(governance_root: str | Path) -> str:
    """工作根相对主目录的写法(文案用)。"""
    return _work_rel(project_name(governance_root))


def document_kinds() -> list[str]:
    """治理文档里有自己目录、不按卡分的用途(决策另有 `governance add decision`)。"""
    return [k for k, spec in declaration()["kinds"].items() if spec["scope"] == "project" and not spec.get("per_card") and k != "decision"]


def project_name(governance_root: str | Path) -> str:
    from tools.aipos_cli.workspace_config import read_project_json

    name = str(read_project_json(governance_root, shared=True).get("project") or "").strip()
    if not name:
        raise ValueError(f"{Path(governance_root)}/project.json: project")
    return name


def work_root(project: str) -> Path:
    """本机工作根(主目录按真实路径, macOS 与 Linux 同规则)。"""
    return Path.home().resolve() / _work_rel(project)


def _validation_declaration() -> dict[str, Any]:
    from tools.schema_loader import load_schema

    return load_schema("roles")["write_boundary"]["validation_root"]


def host_work_root(governance_root: str | Path, given: str) -> str | None:
    """他机工作根: 从给出的绝对路径认出主目录(roles.schema 声明的主目录上级下第一级)。认不出 = None。"""
    parts = PurePosixPath(given).parts
    parents = [str(h).rstrip("/") for h in _validation_declaration()["forbidden_bases"]["home_roots"]]
    if len(parts) < 3 or f"/{parts[1]}" not in parents or ".." in parts:
        return None
    return f"/{parts[1]}/{parts[2]}/{_work_rel(project_name(governance_root))}"


def is_work_root(governance_root: str | Path, path: str) -> bool:
    """path 是不是本项目的工作根(任一主机)。"""
    return path in (str(work_root(project_name(governance_root))), host_work_root(governance_root, path))


def legacy_scratch_root(governance_root: str | Path) -> tuple[Path, bool]:
    """采用标准之前的草稿根 (路径, 是否项目声明的): paths.scratch_root, 未声明 = 系统临时目录下的缺省名。"""
    from tools.aipos_cli.workspace_config import _project_paths_declaration
    from tools.schema_loader import SchemaLoadError

    gov = Path(governance_root)
    paths = _paths(gov)
    declared = (paths.get("previous") or paths).get("scratch_root")
    if declared is not None:
        return Path(declared).expanduser(), True
    template = (_project_paths_declaration().get("scratch_root") or {}).get("default_system_temp")
    if not isinstance(template, str) or "{project}" not in template:
        raise SchemaLoadError("config.schema.json project_json.paths.scratch_root.default_system_temp must contain {project}")
    return Path(tempfile.gettempdir()) / template.replace("{project}", project_name(gov)), False


def draft_roots(governance_root: str | Path) -> list[tuple[Path, bool]]:
    """本机放卡工作文件的根 [(根, 是否标准工作根)]。"""
    gov = Path(governance_root)
    legacy = (legacy_scratch_root(gov)[0], False)
    paths = _paths(gov)
    if not paths.get("adopted_at"):
        return [legacy]
    standard = (work_root(project_name(gov)), True)
    return [standard] if paths["adopted_from_start"] or legacy[0] == standard[0] else [standard, legacy]


def work_dir(governance_root: str | Path, task_id: str, kind: str | None = None) -> Path:
    """这张卡在本机的工作目录; kind = 其下某类(旧卡只有一个目录, 草稿 / 日志 / 构建产物同在)。"""
    gov = Path(governance_root)
    if not follows_standard(gov, task_id):
        return legacy_scratch_root(gov)[0] / task_id.lower()
    base = work_root(project_name(gov)) / task_id
    return base / _dirs("work")[kind] if kind else base


def advisor_dir(work_root_path: str | Path, day: str, taken: set[str]) -> str:
    """给顾问临时目录分配一个没用过的位置: <工作根>/<advisor_dir>/<日期>-<n>。"""
    base = f"{work_root_path}/{declaration()['advisor_dir']}/{day}-"
    n = 1
    while f"{base}{n}" in taken or os.path.lexists(f"{base}{n}"):
        n += 1
    return f"{base}{n}"


# ---------------------------------------------------------------------------
# 查位置 / 认位置
# ---------------------------------------------------------------------------

def _report_key(gov: Path, task_id: str) -> str:
    """这张卡的报告归哪个键: 审计卡 = verdict_root, 其余 = return_root(判定同 next_resolver.card_report_path)。"""
    from tools.aipos_cli.next_resolver import _find_task_in_queue, _read_frontmatter, task_mode_is_audit

    path, _state = _find_task_in_queue(gov, task_id)
    return "verdict_root" if path and task_mode_is_audit(_read_frontmatter(path).get("task_mode")) else "return_root"


def locate(governance_root: str | Path, kind: str, task_id: str | None = None) -> Path:
    """某卡某类文件应在哪里(本机)。按卡号分的用途缺卡号 = ValueError。"""
    gov = Path(governance_root)
    scope = declaration()["kinds"][kind]["scope"]
    if scope == "project":
        return governance_dir(gov, kind, task_id)
    if not task_id:
        raise ValueError(text("need_card", kind=kind))
    if scope == "work":
        return work_dir(gov, task_id, kind)
    return card_file_dir(card_dir(gov, task_id, _report_key(gov, task_id)), kind, standard=follows_standard(gov, task_id))


def _report_patterns() -> list[str]:
    from tools.aipos_cli.next_resolver import _artifact_ingest_declaration

    decl = _artifact_ingest_declaration()
    return [*decl["return"]["return_file_candidates"], *decl["verdict"]["verdict_file_candidates"]]


def _is_report_name(name: str) -> bool:
    import fnmatch

    return any(fnmatch.fnmatchcase(name, str(p)) for p in _report_patterns())


def classify(governance_root: str | Path, path: str | Path) -> dict[str, Any] | None:
    """识别一个路径(只看位置, 不要求文件存在): {kind, task_id, standard: 是否在标准位置, expected: 标准位置}。
    不属于标准管的文件(队列、门记录、项目自己的治理文档…)= None。标准位置与本项目是否已采用无关。"""
    gov = Path(governance_root).expanduser().resolve()
    target = Path(path).expanduser()
    target = Path(os.path.normpath(target if target.is_absolute() else gov / target))
    decl = declaration()
    found = _classify_card(gov, target) or _classify_work(gov, target)
    if found is None:
        for kind, spec in decl["kinds"].items():
            if spec["scope"] != "project":
                continue
            base = gov / _governance_rel(spec["path_key"])
            if target != base and base in target.parents:
                rel = target.relative_to(base).parts
                return {"kind": kind, "task_id": rel[0] if spec.get("per_card") else None, "standard": not spec.get("per_card") or len(rel) > 1,
                        "expected": target}
        return None
    kind, task_id, expected = found
    return {"kind": kind, "task_id": task_id, "standard": expected == target, "expected": expected}


def _governance_rel(path_key: str) -> str:
    from tools.schema_loader import get_governance_path

    return str(get_governance_path(path_key)["path"]).strip("/")


def _classify_card(gov: Path, target: Path) -> tuple[str, str, Path] | None:
    standard_root = gov / standard_card_root()
    roots = [standard_root, *(r for _key, r in card_roots(gov) if r != standard_root)]
    root = next((r for r in roots if r in target.parents), None)
    if root is None:
        return None
    task_id, *rest = target.relative_to(root).parts
    home = standard_root / task_id
    if not rest:
        return "report", task_id, home
    names = _dirs("card")
    if len(rest) == 1 and _is_report_name(rest[0]):
        return (None if root != standard_root and _gate_born(target) else ("report", task_id, home / rest[0]))
    if len(rest) == 1 and rest[0] in names.values():
        return next(k for k, n in names.items() if n == rest[0]), task_id, home / rest[0]
    for known in (names, _dirs("card", legacy=True)):
        kind = next((k for k, name in known.items() if name and name == rest[0]), None)
        if kind:
            return kind, task_id, home.joinpath(names[kind], *rest[1:])
    if root != standard_root and _gate_owned(root / task_id / rest[0]):
        return None
    return "evidence", task_id, home.joinpath(names["evidence"], *rest)


def _classify_work(gov: Path, target: Path) -> tuple[str, str | None, Path] | None:
    root = work_root(project_name(gov))
    names = _dirs("work")
    if root in target.parents:
        task_id, *rest = target.relative_to(root).parts
        if task_id == declaration()["advisor_dir"]:
            return "scratch", None, target
        if not rest or rest[0] in names.values() or _is_run_name(rest[0]):
            return next((k for k, n in names.items() if n and rest and n == rest[0]), "runs"), task_id, target
        return "scratch", task_id, root.joinpath(task_id, names["scratch"], *rest)
    legacy = legacy_scratch_root(gov)[0]
    if legacy not in target.parents:
        return None
    name, *rest = target.relative_to(legacy).parts
    task_id = _card_named(gov, name)
    return ("scratch", task_id, root.joinpath(task_id, names["scratch"], *rest)) if task_id else None


def _is_run_name(name: str) -> bool:
    pattern = re.escape(str(_validation_declaration()["run_id_template"])).replace(re.escape("{n}"), r"\d+")
    return re.fullmatch(pattern, name) is not None


def _card_named(gov: Path, name: str) -> str | None:
    """草稿目录名(旧规则 = 小写卡号)→ 卡号; 对不上唯一一张卡 = None。"""
    from tools.aipos_cli.task_loader import _frontmatter_task_id, iter_queue_task_paths, request_memo

    index = request_memo(("file_layout._card_named", str(gov)),
                         lambda: [tid for p in iter_queue_task_paths(gov) if (tid := _frontmatter_task_id(p))])
    found = {tid for tid in index if tid.lower() == name.lower()}
    return found.pop() if len(found) == 1 else None


def _gate_owned(path: Path) -> bool:
    """旧卡目录与门记录同址时(审计报告根设在裁决记录目录), 门写的东西: 报告快照目录与带 record_type 的记录文件。"""
    from tools.aipos_cli.next_resolver import _artifact_ingest_declaration

    snapshots = Path(str(_artifact_ingest_declaration()["verdict"]["report_snapshot"]["location"])).parent.name
    return path.name == snapshots or _gate_born(path)


def _gate_born(path: Path) -> bool:
    from tools.aipos_cli.frontmatter import FrontmatterReadError, require_frontmatter

    if path.suffix != ".md" or not path.is_file():
        return False
    try:
        return bool(require_frontmatter(path)[0].get("record_type"))
    except (FrontmatterReadError, OSError):
        return False


# ---------------------------------------------------------------------------
# 放错位置: 报告归位, 其余提醒(从不阻塞)
# ---------------------------------------------------------------------------

def misplaced_report(governance_root: str | Path, task_id: str, key: str) -> Path | None:
    """用标准位置的卡, 报告却写到了采用标准之前的卡目录(标准位置还没有写好的报告)= 那份报告; 否则 None。只读。"""
    from tools.aipos_cli.next_resolver import _artifact_ingest_declaration, _pick_candidate, _read_frontmatter, verdict_report_submitted
    from tools.aipos_cli.validation_common import report_body_placeholders

    gov = Path(governance_root)
    old_root = (_paths(gov).get("previous") or {}).get(key)
    if old_root is None or not (Path(old_root) / task_id).is_dir() or not follows_standard(gov, task_id):
        return None
    directory = card_dir(gov, task_id, key)
    if Path(old_root) / task_id == directory:
        return None
    decl = _artifact_ingest_declaration()
    audit = key == "verdict_root"
    names = [str(c) for c in (decl["verdict"]["verdict_file_candidates"] if audit else decl["return"]["return_file_candidates"])]

    def written(path: Path) -> bool:
        if _gate_born(path) or report_body_placeholders(path.read_text(encoding="utf-8", errors="replace")):
            return False
        return not audit or verdict_report_submitted(_read_frontmatter(path, allow_missing_block=True))

    return None if _pick_candidate(directory, names, ready=written) else _pick_candidate(Path(old_root) / task_id, names, ready=written)


def restore_report(governance_root: str | Path, task_id: str) -> list[str]:
    """交回入门前: 写错地方的报告移到标准位置; 同目录里标准子目录也一并移, 除非报告正文写着原路径(移走就断链)。返回提醒(空 = 没有)。"""
    from tools.aipos_cli.frontmatter import FrontmatterReadError
    from tools.aipos_cli.task_loader import AmbiguousTaskCard

    gov = Path(governance_root)
    try:
        key = _report_key(gov, task_id)
    except (AmbiguousTaskCard, FrontmatterReadError):
        return []  # 卡面本身的问题由入门校验说明
    source = misplaced_report(gov, task_id, key)
    if source is None:
        return []
    directory = card_dir(gov, task_id, key)
    moves = [(source, directory / _report_patterns()[0])]
    cited = any(form in source.read_text(encoding="utf-8", errors="replace") for form in (str(source.parent), os.path.relpath(source.parent, gov)))
    if not cited:
        moves += [(source.parent / n, directory / n) for n in sorted(set(_dirs("card").values()) - {""})
                  if (source.parent / n).is_dir() and not (directory / n).exists()]
    out = []
    for old, new in moves:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old), str(new))
            out.append(text("moved", source=old, target=new))
        except OSError as exc:
            out.append(text("move_failed", source=old, target=new, error=f"{type(exc).__name__}: {exc}"))
    return out


def loose_notice(governance_root: str | Path, task_id: str) -> list[str]:
    """标准卡目录里不在固定子目录的东西(只提醒: 报告可能写着原路径)。"""
    gov = Path(governance_root)
    if not follows_standard(gov, task_id):
        return []
    directory = card_dir(gov, task_id)
    known = sorted(set(_dirs("card").values()) - {""})
    loose = sorted(p.name for p in directory.iterdir() if not p.name.startswith(".") and not (p.name in known if p.is_dir() else _is_report_name(p.name))) \
        if directory.is_dir() else []
    if not loose:
        return []
    shown = ", ".join(loose[:5]) + (f" (+{len(loose) - 5})" if len(loose) > 5 else "")
    return [text("loose", directory=directory, names=shown, dirs=", ".join(known))]


# ---------------------------------------------------------------------------
# 给人看: `lybra project where` 与升级预演
# ---------------------------------------------------------------------------

def where_lines(governance_root: str | Path, *, task_id: str | None = None, kind: str | None = None, path: str | None = None) -> tuple[dict[str, Any], list[str]]:
    """(机读结果, 人读行)。path = 认一个路径; 否则列某卡(缺 = 本项目)各类文件的位置。未知用途 = ValueError。"""
    gov = Path(governance_root)
    labels = {k: text(f"kinds.{k}") for k in declaration()["kinds"]}
    if path:
        from tools.aipos_cli.moved_files import current_path

        moved = None if os.path.lexists(gov / Path(path).expanduser()) else current_path(gov, path)  # AIPOS-F337: 归位前的旧路径
        if moved:
            return {"path": path, "moved_to": str(moved[0]), "run_id": moved[1]}, [text("where_moved", path=path, target=moved[0], run_id=moved[1])]
        got = classify(gov, path)
        if got is None:
            return {"path": path, "kind": None}, [text("where_unknown", path=path)]
        view = {"path": path, **got, "expected": str(got["expected"])}
        if not got["standard"]:
            return view, [text("where_misplaced", path=path, expected=view["expected"])]
        card = text("where_card", task_id=got["task_id"]) if got["task_id"] else ""
        return view, [text("where_standard", path=path, label=labels[got["kind"]], card=card)]
    kinds = declaration()["kinds"]
    if kind and kind not in kinds:
        raise ValueError(f"{kind!r}: {', '.join(kinds)}")
    current = bool(task_id) and follows_standard(gov, task_id)
    wanted = [kind] if kind else [k for k, spec in kinds.items() if bool(task_id) == (spec["scope"] != "project" or bool(spec.get("per_card")))
                                  and (k != "runs" or current)]  # 旧卡的验证运行位置 = 当时的声明
    places = {k: str(locate(gov, k, task_id)) for k in wanted}
    lines = [text("where_line", label=labels[k], path=p) for k, p in places.items()]
    if task_id and not current and _paths(gov).get("adopted_at"):
        lines.append(text("legacy_card", task_id=task_id))
    return {"task_id": task_id, "places": places}, lines


def layout_upgrade_step(governance_root: str | Path, *, dry_run: bool = True) -> dict[str, Any]:
    """`lybra project upgrade` 的目录标准一步(声明 verbs.schema upgrade_steps file_layout): 预演 = 列现在与标准的差异(零写入);
    确认 = 只写 project.json file_layout.adopted_at, 不动任何文件。返回 {adopted, change, details, written, project_json}。"""
    from tools.aipos_cli.clock import iso_z
    from tools.aipos_cli.workspace_config import project_json_path, project_paths, update_project_json

    gov = Path(governance_root)
    out: dict[str, Any] = {"adopted": _paths(gov).get("adopted_at"), "change": text("upgrade_adopt"), "details": [], "written": False,
                           "project_json": str(project_json_path(gov))}
    if out["adopted"]:
        return out
    out["details"] = _differences(gov)
    if not dry_run:
        outcome = update_project_json(gov, lambda data: data.update(file_layout={"adopted_at": iso_z()}), verify=project_paths, dry_run=False)
        out["written"] = bool(outcome["written"])
    return out


def _differences(gov: Path) -> list[str]:
    """现在与标准的差异(只读)。"""
    from tools.aipos_cli.task_loader import QUEUE_TERMINAL_STATES, iter_queue_task_paths
    from tools.aipos_cli.workspace_config import read_project_json

    lines: list[str] = []
    standard = gov / standard_card_root()
    roots = card_roots(gov)
    for key, root in roots:
        if root != standard and key != "task_cards_root":
            lines.append(text("upgrade_root", label=text("kinds.report"), current=root, standard=standard))
    scratch, work = legacy_scratch_root(gov)[0], work_root(project_name(gov))
    lines.append(text("upgrade_root", label=text("kinds.scratch"), current=scratch, standard=work))
    names = sorted(set(_dirs("card").values()) - {""})
    present = {entry.name for _key, root in roots if root.is_dir() for card in os.scandir(root) if card.is_dir(follow_symlinks=False)
               for entry in os.scandir(card.path) if entry.is_dir(follow_symlinks=False)}
    lines.append(text("upgrade_dirs", count=len(present), standard=len(names), names=", ".join(names)))
    documents = gov / _governance_rel("governance_docs")
    if documents.is_dir():
        lines.append(text("upgrade_docs", count=sum(1 for p in documents.iterdir() if p.is_file())))
    section = read_project_json(gov, shared=True).get("validation_roots") or {}
    bases = {(e.get("host"), e.get("base")) for e in section.get("declarations") or [] if isinstance(e, dict)}
    if bases:
        lines.append(text("upgrade_bases", count=len(bases), work_root=work_root_rel(gov)))
    lines.append(text("upgrade_inflight", count=sum(1 for p in iter_queue_task_paths(gov) if p.parent.name not in QUEUE_TERMINAL_STATES)))
    rule = _ignored_by(gov, standard)
    if rule and not all(_ignored_by(gov, root) for _key, root in roots):
        lines.append(text("upgrade_ignored", path=standard, rule=rule))
    return lines


def _ignored_by(gov: Path, directory: Path) -> str | None:
    """治理仓里忽略这个目录下文件的规则(文件:行:规则); 不忽略 / 不在 git 仓 = None。只读。"""
    import subprocess

    try:
        proc = subprocess.run(["git", "-C", str(gov), "check-ignore", "-v", "--no-index", "--", str(directory / "x" / _report_patterns()[0])],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{type(exc).__name__}: {exc}"
    return proc.stdout.split("\t")[0].strip() if proc.returncode == 0 and proc.stdout.strip() else None


from tools.aipos_cli._cli_entry_guard import check_direct_invocation  # noqa: E402
check_direct_invocation(__name__)
