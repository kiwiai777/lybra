"""AIPOS-F318 / AIPOS-F353 — 顾问之间的交接(`lybra handoff`)的记录读写。

写给总顾问 / Owner 的交接留在事情所在的项目, 写给项目顾问的落在对方项目; 答复写回原项目并签收原件。
- 记录: record_writer.record_dir(kind=handoffs)(与结案记录同目录: 5_tasks/records/closures/<卡>/); 不挂卡的用声明的项目级目录名。
- 正文与附件: 标准交接目录(file_layout.governance_dir "handoff")下 <交接 ID>/, 记录里写治理根相对路径。
- 声明与文案: verbs.schema lybra_handoff(唯一读取口 _handoff_declaration / text)。
只追加、缺省预演; 文字与文本附件疑含凭据即拒、零写入。接手 / 归还见 handoff_takeover, 显示与命令行见 handoff_cli。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import shlex
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

from tools.aipos_cli.clock import iso_z, utc_now, file_slug

# ---------------------------------------------------------------------------
# 声明读取口(verbs.schema handoff 节, 唯一读取)
# ---------------------------------------------------------------------------

_VALID_KINDS: tuple[str, ...] | None = None
_VALID_TO_ROLES: tuple[str, ...] | None = None


def _handoff_declaration() -> dict[str, Any]:
    """verbs.schema.json verbs.lybra_handoff 节(唯一读取口)。缺 = SchemaLoadError(fail-closed)。"""
    from tools.schema_loader import SchemaLoadError, code_repo_schema_root, load_schema

    schema = load_schema("verbs", code_repo_schema_root())
    verbs = schema.get("verbs", {}) if isinstance(schema, dict) else {}
    decl = verbs.get("lybra_handoff") if isinstance(verbs, dict) else None
    if not isinstance(decl, dict):
        raise SchemaLoadError("verbs.schema.json lybra_handoff 未声明(AIPOS-F318)")
    return decl


def text(key: str, /, **values: Any) -> str:
    """一条已声明文案(双语渲染值; 出声点按用户语言 pick)。"""
    from tools.aipos_cli.i18n import block_localize

    return block_localize(_handoff_declaration()["texts"], key, values, where="verbs.schema.json lybra_handoff.texts")


def valid_kinds() -> list[str]:
    """kind 枚举值(声明 verbs.schema lybra_handoff.kinds)。"""
    global _VALID_KINDS
    if _VALID_KINDS is None:
        decl = _handoff_declaration()
        kinds = decl.get("kinds")
        if not isinstance(kinds, list) or not kinds or not all(isinstance(k, str) and k for k in kinds):
            from tools.schema_loader import SchemaLoadError
            raise SchemaLoadError("verbs.schema.json lybra_handoff.kinds 未声明齐")
        _VALID_KINDS = tuple(kinds)
    return list(_VALID_KINDS)


def valid_to_roles() -> list[str]:
    """to_role 枚举值(声明 verbs.schema lybra_handoff.to_roles)。"""
    global _VALID_TO_ROLES
    if _VALID_TO_ROLES is None:
        decl = _handoff_declaration()
        roles = decl.get("to_roles")
        if not isinstance(roles, list) or not roles or not all(isinstance(r, str) and r for r in roles):
            from tools.schema_loader import SchemaLoadError
            raise SchemaLoadError("verbs.schema.json lybra_handoff.to_roles 未声明齐")
        _VALID_TO_ROLES = tuple(roles)
    return list(_VALID_TO_ROLES)


# ---------------------------------------------------------------------------
# 路径解析
# ---------------------------------------------------------------------------

def _handoffs_root(governance_root: Path) -> Path:
    """交接记录根目录: 经 record_writer.record_dir 解析(AIPOS-F109 件①)"""
    from tools.aipos_cli.record_writer import record_dir
    return record_dir(governance_root, "handoffs")


def _task_handoffs_dir(governance_root: Path, task_id: str) -> Path:
    """一张卡(或项目级目录名)的交接记录目录。"""
    return _handoffs_root(governance_root) / task_id


def _generate_handoff_id(task_id: str, moment: datetime) -> str:
    """生成交接 ID: handoff_<task_id>_<YYYYMMDD_HHMMSS>_<8位hex>"""
    slug = file_slug("compact", moment)
    hex_suffix = secrets.token_hex(4)
    return f"handoff_{task_id}_{slug}_{hex_suffix}"


def project_name(governance_root: Path) -> str:
    from tools.aipos_cli.workspace_config import read_project_json

    return str((read_project_json(governance_root) or {}).get("project") or "").strip() or Path(governance_root).name


def registered_projects(governance_root: Path, home_root: Path | None = None) -> dict[str, Path]:
    """本机已注册项目 {项目名: 治理根}(注册判据唯一 workspace_config._project_candidates)。home 根 = 显式 > 注册了本治理根的上一级目录 >
    resolve_home_root。"""
    from tools.aipos_cli.workspace_config import _project_candidates, resolve_home_root

    root = Path(governance_root).resolve()
    home = Path(home_root) if home_root else root.parent if root.name in _project_candidates(root.parent) else resolve_home_root()
    return {project_name(home / name): home / name for name in _project_candidates(home)}


def command(governance_root: Path, *argv: str) -> str:
    """可直接照抄的命令(尖括号占位原样)。"""
    parts = [a if a.startswith("<") else shlex.quote(a) for a in (*argv, "--workspace-root", str(governance_root))]
    return "lybra " + " ".join(parts)


class HandoffError(ValueError):
    """交接被拒(零写入)。str() = `<拒因码>: <缺省语言文案>`; 出声点经 localized() 取用户语言。"""

    def __init__(self, code: str, message: Any) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message

    def localized(self, lang: str | None) -> str:
        from tools.aipos_cli.i18n import pick

        return f"{self.code}: {pick(self.message, lang)}"


# ---------------------------------------------------------------------------
# 凭据守卫(复用既有 credential_guard)
# ---------------------------------------------------------------------------

def _check_credentials(text: str) -> list[dict[str, Any]]:
    """文本过凭据守卫(credential_guard 唯一判定)。命中 = 返回非空列表(调用方 fail-closed 拒收零写入)。"""
    from tools.aipos_cli.credential_guard import credential_guard_declaration, credential_hits

    decl = credential_guard_declaration()
    if decl is None:
        return []
    return credential_hits(text, decl)


def _guard_text(value: str, *, field: str) -> None:
    """单段文本凭据守卫: 命中 = 拒(HANDOFF_CREDENTIAL_DETECTED, 零写入); 只报字段与种类, 不回显值。"""
    hits = _check_credentials(value)
    if hits:
        kinds = ", ".join(sorted({h["kind"] for h in hits}))
        from tools.aipos_cli.i18n import concat

        raise HandoffError("HANDOFF_CREDENTIAL_DETECTED", concat(f"{field} ({kinds}): ", text("error_credential")))


# ---------------------------------------------------------------------------
# 正文与附件
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Material:
    """一份随交接收进标准交接目录的文件。name = 落盘文件名, original = 原文件名。"""

    name: str
    data: bytes
    original: str
    is_body: bool = False


def _clean_name(raw: str) -> str:
    """附件名: 只取末段; 隐藏名 / 控制字符 = 拒。代码扩展名改存 <名>.<扩展>.txt(治理仓不收代码文件)。"""
    from tools.aipos_cli.governance_guardrails import is_code_file, load_guardrail_declarations

    name = Path(str(raw).replace("\\", "/")).name
    if not name or name.startswith(".") or any(ord(c) < 32 or ord(c) == 127 for c in name) or len(name.encode("utf-8")) > 200:
        raise HandoffError("HANDOFF_MATERIAL_INVALID", text("error_material_name", name=repr(name or raw)))
    return f"{name}.txt" if is_code_file(name, load_guardrail_declarations()) else name


def build_material(body: tuple[str, bytes] | None, attachments: list[tuple[str, bytes]]) -> list[Material]:
    """正文 + 附件 → 待落盘文件(核名字、数量、大小、凭据; 任一不合 = 拒, 零写入)。"""
    decl = _handoff_declaration()
    limits = decl["limits"]
    out = [Material(str(decl["storage"]["material_body_name"]), body[1], Path(body[0]).name, True)] if body else []
    out += [Material(_clean_name(name), data, Path(name).name) for name, data in attachments]
    seen: set[str] = set()
    for item in out:
        if item.name.casefold() in seen:
            raise HandoffError("HANDOFF_MATERIAL_INVALID", text("error_material_name", name=item.name))
        seen.add(item.name.casefold())
        _guard_text(item.original, field="attachment name")
        if b"\0" not in item.data[:8192]:  # 二进制附件无从按文本检查
            _guard_text(item.data.decode("utf-8", errors="replace"), field=item.original)
    if len(out) > int(limits["max_files"]) or sum(len(i.data) for i in out) > int(limits["max_total_mb"]) * 1024 * 1024:
        raise _limit_error()
    return out


def _limit_error() -> HandoffError:
    limits = _handoff_declaration()["limits"]
    return HandoffError("HANDOFF_MATERIAL_INVALID", text("error_material_limit", max_files=limits["max_files"], max_mb=limits["max_total_mb"]))


def read_material_files(body_file: str | None, attach: list[str]) -> list[Material]:
    """本机文件 → 待落盘文件。先核大小再读。"""
    budget = int(_handoff_declaration()["limits"]["max_total_mb"]) * 1024 * 1024

    def read(raw: str) -> tuple[str, bytes]:
        nonlocal budget
        path = Path(raw).expanduser()
        if not path.is_file():
            raise HandoffError("HANDOFF_MATERIAL_INVALID", text("error_material_missing", path=raw))
        budget -= path.stat().st_size
        if budget < 0:
            raise _limit_error()
        return path.name, path.read_bytes()

    return build_material(read(body_file) if body_file else None, [read(a) for a in attach])


def read_material_bundle(stream: BinaryIO, body_file: str | None) -> list[Material]:
    """标准输入的 tar 流 → 待落盘文件(他机经 ssh 递交正文与附件用)。只收普通文件, 链接 / 设备 = 拒; 名字只取末段, 不按包内路径落盘。"""
    import tarfile

    limits = _handoff_declaration()["limits"]
    budget = int(limits["max_total_mb"]) * 1024 * 1024
    files: list[tuple[str, bytes]] = []
    try:
        with tarfile.open(fileobj=stream, mode="r|*") as bundle:
            for member in bundle:
                name = Path(member.name).name
                if member.isdir() or name.startswith("._"):  # macOS tar 附带的资源叉文件
                    continue
                if not member.isreg():
                    raise HandoffError("HANDOFF_MATERIAL_INVALID", text("error_material_missing", path=member.name))
                budget -= member.size
                if budget < 0 or len(files) >= int(limits["max_files"]):
                    raise _limit_error()
                handle = bundle.extractfile(member)
                files.append((name, handle.read() if handle else b""))
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise HandoffError("HANDOFF_MATERIAL_INVALID", text("error_bundle", error=str(exc))) from exc
    if not body_file:
        return build_material(None, files)
    wanted = Path(body_file).name
    body = next((f for f in files if f[0] == wanted), None)
    if body is None:
        raise HandoffError("HANDOFF_MATERIAL_INVALID", text("error_bundle_body", name=wanted))
    return build_material(body, [f for f in files if f is not body])


def material_dir(governance_root: Path, handoff_id: str) -> Path:
    """一条交接的正文与附件目录: 标准交接目录(lybra project where --kind handoff 同一位置)/<交接 ID>。"""
    from tools.aipos_cli.file_layout import governance_dir

    return governance_dir(governance_root, str(_handoff_declaration()["storage"]["material_dir_key"])) / handoff_id


# ---------------------------------------------------------------------------
# write: 写交接记录
# ---------------------------------------------------------------------------

def project_level_dir() -> str:
    return str(_handoff_declaration()["storage"]["project_level_dir"])


def write_handoff(
    governance_root: Path,
    *,
    task_id: str | None = None,
    kind: str,
    from_actor: str,
    to_role: str,
    summary: str,
    evidence: dict[str, Any] | None = None,
    next_action: str | None = None,
    confirm: bool = False,
    tried: str | None = None,
    quotes: list[dict[str, str]] | None = None,
    to_instance: str | None = None,
    from_project: str | None = None,
    in_reply_to: str | None = None,
    material: list[Material] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """写一条交接记录(只追加)。task_id 空 = 项目级。extra = 接手 / 归还记录的附加字段。
    返回 {ok, dry_run, handoff_id, path, preview, material, written(治理根相对路径, 供落账)}。"""
    _validate_write_params(kind=kind, from_actor=from_actor, to_role=to_role, summary=summary)
    folder = str(task_id or "").strip() or project_level_dir()
    optional = {"from_project": from_project, "to_instance": to_instance, "in_reply_to": in_reply_to, "tried": tried, "quotes": quotes,
                "evidence": evidence, "next_action": next_action, **(extra or {})}
    for field, value in {"summary": summary, "from_actor": from_actor, **optional}.items():
        if value:
            _guard_text(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True), field=field)

    from tools.aipos_cli.record_writer import record_dir, render_markdown, validate_record_b4_on_write

    governance_root = Path(governance_root)
    now = utc_now()
    handoff_id = _generate_handoff_id(folder, now)
    target_path = record_dir(governance_root, "handoffs", folder) / f"{handoff_id}.md"
    files = list(material or [])
    store = material_dir(governance_root, handoff_id)

    metadata: dict[str, Any] = {"record_type": "handoff", "handoff_id": handoff_id}
    if task_id:
        metadata["task_id"] = task_id
    metadata.update({"kind": kind, "from_actor": from_actor, "to_role": to_role, "summary": summary, "created_at": iso_z(now)})
    metadata.update({k: v for k, v in optional.items() if v})
    for item in files:
        entry = {"path": (store / item.name).relative_to(governance_root).as_posix(), "original_name": item.original,
                 "sha256": hashlib.sha256(item.data).hexdigest()}
        if item.is_body:
            metadata["body_file"] = entry
        else:
            metadata.setdefault("attachments", []).append(entry)

    body = f"# Handoff: {kind}\n\n{summary}\n"
    if tried:
        body += f"\n**Tried**: {tried}\n"
    for quote in quotes or []:
        body += f"\n> {quote['text']}\n>\n> — {quote['source']}\n"
    if next_action:
        body += f"\n**Next action**: {next_action}\n"
    content = render_markdown(metadata, body)
    result = {"ok": True, "dry_run": not confirm, "handoff_id": handoff_id, "path": None, "preview": content,
              "material": str(store) if files else None, "written": []}
    if not confirm:
        return result

    # AIPOS-F322 件①: Schema-on-Write B④——写盘前强制校验 record_type
    validate_record_b4_on_write(content, record_id=handoff_id)
    paths: list[Path] = []
    try:
        if files:
            store.mkdir(parents=True)  # 目录名含本次 ID, 已存在 = 报错, 不覆盖
            for item in files:
                paths.append(store / item.name)
                paths[-1].write_bytes(item.data)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with target_path.open("x", encoding="utf-8") as handle:  # 记录最后写: 读到记录时附件已齐
            handle.write(content)
    except OSError:
        for path in paths:
            path.unlink(missing_ok=True)
        if paths:
            store.rmdir()
        raise
    paths.append(target_path)
    return {**result, "path": str(target_path), "preview": None, "written": [p.relative_to(governance_root).as_posix() for p in paths]}


def _validate_write_params(
    *,
    kind: str,
    from_actor: str,
    to_role: str,
    summary: str,
) -> None:
    """校验 write 参数(fail-closed: 非法值 = ValueError 拒收零写入)。"""
    if not kind or str(kind) not in valid_kinds():
        raise ValueError(f"HANDOFF_INVALID: kind 须为 {valid_kinds()} 之一, 得到 {kind!r}")
    if not from_actor or not str(from_actor).strip():
        raise ValueError("HANDOFF_INVALID: from_actor 不可为空")
    if not to_role or str(to_role) not in valid_to_roles():
        raise ValueError(f"HANDOFF_INVALID: to_role 须为 {valid_to_roles()} 之一, 得到 {to_role!r}")
    if not summary or not str(summary).strip():
        raise ValueError("HANDOFF_INVALID: summary 不可为空")


def land(root: Path, written: list[str], actor: str, handoff_id: str) -> dict[str, Any] | None:
    """写出的记录与文件提交进治理仓(唯一实现 land_written_paths); 治理根不是 git 仓 = None。"""
    import subprocess

    from tools.aipos_cli.governance_commit import land_written_paths

    probe = subprocess.run(["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True)
    if not written or probe.returncode != 0:
        return None
    return land_written_paths(root, written, actor, command="handoff", handoff_id=handoff_id)


# ---------------------------------------------------------------------------
# list: 列出交接记录
# ---------------------------------------------------------------------------

def _parse_handoff_file(path: Path) -> dict[str, Any] | None:
    """解析单个交接记录文件。解析失败 = None(不报错, 跳过)。"""
    from tools.aipos_cli.frontmatter import parse_markdown_frontmatter

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    meta, _body, _warnings = parse_markdown_frontmatter(text)
    if not meta or not isinstance(meta.get("handoff_id"), str):
        return None
    return {**meta, "_path": str(path)}


def _parse_ack_file(path: Path) -> dict[str, Any] | None:
    """解析单个签收记录文件。解析失败 = None。"""
    from tools.aipos_cli.frontmatter import parse_markdown_frontmatter

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    meta, _body, _warnings = parse_markdown_frontmatter(text)
    if not meta or not isinstance(meta.get("handoff_id"), str):
        return None
    return {**meta, "_path": str(path)}


def _acked_handoff_ids(governance_root: Path, task_id: str) -> set[str]:
    """已签收的 handoff_id 集合(扫描 <task_id>/ack_*.md)。"""
    task_dir = _task_handoffs_dir(governance_root, task_id)
    if not task_dir.is_dir():
        return set()
    acked: set[str] = set()
    for ack_path in sorted(task_dir.glob("ack_*.md")):
        ack = _parse_ack_file(ack_path)
        if ack and ack.get("handoff_id"):
            acked.add(str(ack["handoff_id"]))
    return acked


def list_handoffs(
    governance_root: Path,
    *,
    task_id: str | None = None,
    to_role: str | None = None,
    pending_only: bool = False,
    home_root: Path | None = None,
) -> list[dict[str, Any]]:
    """列出交接记录。

    - task_id: 只列该卡的交接
    - to_role: 只列目标角色为该值的交接
    - pending_only: 只列未签收的交接
    - home_root: 跨项目聚合(扫描 home_root 下所有已注册项目的 handoffs)
    """
    governance_root = Path(governance_root)

    if home_root is not None:
        return _list_cross_project(home_root=Path(home_root), to_role=to_role, pending_only=pending_only)

    if task_id:
        return _list_single_task(governance_root, task_id=task_id, to_role=to_role, pending_only=pending_only)

    # 无 task_id: 列所有交接
    handoffs_root = _handoffs_root(governance_root)
    if not handoffs_root.is_dir():
        return []
    results: list[dict[str, Any]] = []
    for task_dir in sorted(handoffs_root.iterdir()):
        if not task_dir.is_dir():
            continue
        tid = task_dir.name
        results.extend(_list_single_task(governance_root, task_id=tid, to_role=to_role, pending_only=pending_only))
    return results


def _list_single_task(
    governance_root: Path,
    *,
    task_id: str,
    to_role: str | None = None,
    pending_only: bool = False,
    unreadable: list[str] | None = None,
) -> list[dict[str, Any]]:
    """单卡交接列表。unreadable 给出 = 读不出的记录路径追加进去(不静默跳过)。"""
    task_dir = _task_handoffs_dir(governance_root, task_id)
    if not task_dir.is_dir():
        return []
    acked = _acked_handoff_ids(governance_root, task_id)
    results: list[dict[str, Any]] = []
    for path in sorted(task_dir.glob("handoff_*.md")):
        record = _parse_handoff_file(path)
        if record is None:
            if unreadable is not None:
                unreadable.append(path.name)
            continue
        if to_role and str(record.get("to_role") or "") != to_role:
            continue
        hid = str(record.get("handoff_id") or "")
        if pending_only and hid in acked:
            continue
        # 清理内部字段
        clean = {k: v for k, v in record.items() if not k.startswith("_")}
        clean["acked"] = hid in acked
        results.append(clean)
    return results


def _list_cross_project(
    *,
    home_root: Path,
    to_role: str | None = None,
    pending_only: bool = False,
) -> list[dict[str, Any]]:
    """跨项目聚合交接列表(扫描 home_root 下所有已注册项目)。"""
    results: list[dict[str, Any]] = []
    # 扫描 home_root 下的项目(每个含 project.json 的子目录)
    for project_dir in sorted(home_root.iterdir()):
        if not project_dir.is_dir():
            continue
        project_json = project_dir / "project.json"
        if not project_json.is_file():
            continue
        # 这是一个治理根
        handoffs_root = _handoffs_root(project_dir)
        if not handoffs_root.is_dir():
            continue
        for task_dir in sorted(handoffs_root.iterdir()):
            if not task_dir.is_dir():
                continue
            tid = task_dir.name
            items = _list_single_task(project_dir, task_id=tid, to_role=to_role, pending_only=pending_only)
            for item in items:
                item["project"] = project_dir.name
                item["governance_root"] = str(project_dir)
            results.extend(items)
    return results


# ---------------------------------------------------------------------------
# ack: 签收交接记录
# ---------------------------------------------------------------------------

def ack_handoff(
    governance_root: Path,
    *,
    handoff_id: str,
    actor: str,
    note: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """签收一条交接记录(append-only 独立签收记录)。

    幂等: 已签收再签返回 ok=True, already_acked=True, 不报错不重复写入。
    不存在的 handoff_id fail-closed 拒收 HANDOFF_NOT_FOUND。
    """
    if not handoff_id or not str(handoff_id).strip():
        raise ValueError("HANDOFF_INVALID: handoff_id 不可为空")
    if not actor or not str(actor).strip():
        raise ValueError("HANDOFF_INVALID: actor 不可为空")
    # 凭据守卫
    _guard_text(actor, field="actor")
    if note:
        _guard_text(note, field="note")

    governance_root = Path(governance_root)
    # 找到 handoff_id 对应的交接记录
    handoff_record = _find_handoff(governance_root, handoff_id)
    if handoff_record is None:
        from tools.aipos_cli.i18n import concat

        raise HandoffError("HANDOFF_NOT_FOUND", concat(text("error_not_found"), f": {handoff_id}"))

    task_dir = Path(handoff_record["_path"]).parent  # 与原件同目录(项目级交接没有 task_id)
    task_id = task_dir.name

    # 检查是否已签收(幂等)
    acked = _acked_handoff_ids(governance_root, task_id)
    if handoff_id in acked:
        return {"ok": True, "already_acked": True, "dry_run": not confirm, "handoff_id": handoff_id, "path": None}

    now = utc_now()
    slug = file_slug("compact", now)
    ack_filename = f"ack_{handoff_id}_{slug}.md"
    ack_path = task_dir / ack_filename

    metadata: dict[str, Any] = {
        "record_type": "handoff_ack",
        "handoff_id": handoff_id,
        **({"task_id": task_id} if handoff_record.get("task_id") else {}),
        "acked_by": actor,
        "acked_at": iso_z(now),
    }
    if note:
        metadata["note"] = note

    from tools.aipos_cli.record_writer import render_markdown
    body = f"# Ack: {handoff_id}\n\nAcked by {actor} at {iso_z(now)}\n"
    if note:
        body += f"\n**Note**: {note}\n"
    content = render_markdown(metadata, body)

    if not confirm:
        return {"ok": True, "already_acked": False, "dry_run": True, "handoff_id": handoff_id, "path": None, "preview": content}

    # --confirm: 落盘
    # AIPOS-F322 件①: Schema-on-Write B④——写盘前强制校验 record_type
    from tools.aipos_cli.record_writer import validate_record_b4_on_write
    validate_record_b4_on_write(content, record_id=handoff_id)
    task_dir.mkdir(parents=True, exist_ok=True)
    ack_path.write_text(content, encoding="utf-8")
    return {"ok": True, "already_acked": False, "dry_run": False, "handoff_id": handoff_id, "path": str(ack_path),
            "written": [ack_path.relative_to(governance_root).as_posix()]}


def _find_handoff(governance_root: Path, handoff_id: str) -> dict[str, Any] | None:
    """按 handoff_id 查找交接记录(扫描所有 task 目录)。"""
    handoffs_root = _handoffs_root(governance_root)
    if not handoffs_root.is_dir():
        return None
    for task_dir in sorted(handoffs_root.iterdir()):
        if not task_dir.is_dir():
            continue
        target = task_dir / f"{handoff_id}.md"
        if target.is_file():
            return _parse_handoff_file(target)
    return None


# ---------------------------------------------------------------------------
# pending_handoffs: 供 next_resolver 使用
# ---------------------------------------------------------------------------

def pending_handoffs_for_task(governance_root: Path, task_id: str) -> list[dict[str, Any]]:
    """返回该卡所有未签收交接回执的关键字段(按时间升序)。

    返回字段: handoff_id, kind, from_actor, to_role, summary, evidence, next_action, created_at
    无未签收时返回 []。
    """
    items = _list_single_task(governance_root, task_id=task_id, pending_only=True)
    result: list[dict[str, Any]] = []
    for item in items:
        result.append({
            "handoff_id": item.get("handoff_id", ""),
            "kind": item.get("kind", ""),
            "from_actor": item.get("from_actor", ""),
            "to_role": item.get("to_role", ""),
            "summary": item.get("summary", ""),
            "evidence": item.get("evidence"),
            "next_action": item.get("next_action"),
            "created_at": item.get("created_at", ""),
        })
    return result
