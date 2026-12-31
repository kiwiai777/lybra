#!/usr/bin/env python3
"""AIPOS-F190 件③: 跨机临时验证根的主机侧检查入口(纯 python3 标准库单文件; 不 import 产品其他模块)。

一句话: 远端主机上的路径在治理根所在机无法 resolve(符号链接 / 真实路径只在目标主机可知), 故由本文件在**目标主机**上对
realpath 做与 write-boundary 同一判定并 fail-closed; 主机身份(指纹)也只在此一处计算——治理根侧
tools/aipos_cli/validation_root.py 直接 import 本模块的同名函数(声明时记录指纹、本机判定 realpath), 禁第二份实现。

下发: `lybra project validation-root helper` 原样打印本文件(开工稿给出取用命令与 sha256 核对); 在目标主机运行:
  python3 validation_root_helper.py fingerprint
      打印本机主机指纹(hfp1:…)与主机名; 只读。
  python3 validation_root_helper.py check --run-dir <base>/<卡ID>/<run-id> --path <目标> --expect-fingerprint <hfp1:…>
      退出码 0 且末行 `ALLOW …` = 允许; 其余(含 3 = 拒 / 2 = 用法或环境错 / 无输出)一律视为拒。
  python3 validation_root_helper.py snapshot --out <文件> <目录>...
      系统服务副作用核验: 列出目录下文件(相对路径 / 大小 / mtime), 写 JSON 到 --out(--out 须在本 run 目录内); 只读被列目录。
  python3 validation_root_helper.py compare <前.json> <后.json>
      前后清单比对: 打印新增 / 删除 / 变更; 无变化退出 0, 有变化退出 4(由报告如实列出, 不静默)。
  python3 - init-run --base <base> --run-dir <base>/<卡ID>/<run-id> --expect-fingerprint <hfp1:…> --expires-at <ISO> --seal <vri1:…>
      AIPOS-F191 目录链初始化(run-start 后第一步; 完整命令由产品铸: run-start --confirm 输出 / 开工稿 / `validation-root init-command`;
      run 目录尚不存在, 故 helper 经管道交给 `python3 -` 运行, 不落盘): 只用 mkdir 建缺失的目录链(base 最近已存在祖先之下
      → base → <base>/<卡ID> → run 目录, 新建一律 0700), 不写任何文件(证据追加到 run 目录内 .lybra-vr/init-run.jsonl);
      逐级拒软链 / 非目录 / 他人属主, 最近已存在祖先当前用户不可写(须提权的位置)= 拒并给人话出口;
      已存在且合规 = 幂等(退出 0)。末行 `INIT_OK …` + 退出码 0 = 成功; 其余(3 = 拒 / 2 = 用法或环境错)一律视为未建。

  AIPOS-F194 iOS 本 run 专用模拟器(Owner 10-20 定; 声明 roles.schema write_boundary.validation_root.ios_simulator; 只调
  `xcrun simctl create` / `xcrun simctl delete <本 run UDID>`, 不 boot / erase / delete 他台, 不 delete all / unavailable):
  python3 validation_root_helper.py sim-create --run-dir <run> --expect-fingerprint <hfp1:…> --device-type <设备型号 id> --runtime <运行时 id>
      在 Xcode 缺省设备集(~/Library/Developer/CoreSimulator/Devices)由本 run 新建一台 lybra-<卡ID>-<run-id>; 前后对 Devices
      顶层 UDID 清单拍快照, 新 UDID 与快照写 <run>/.lybra-vr/simulator.json; 末行 `SIM_CREATED udid=…` + 退出码 0 = 只多出这一台。
  python3 validation_root_helper.py sim-verify --run-dir <run> --expect-fingerprint <hfp1:…>
      运行中核验: 当前 Devices 顶层 = 建前清单 + 本 run 这一台(只多出这一台、未删他台); 末行 `SIM_OK` + 退出码 0。
  python3 validation_root_helper.py sim-delete --run-dir <run> --expect-fingerprint <hfp1:…>
      删除本 run 这一台(先核设备目录真实存在且 device.plist name = 本 run 名), 再比对「只少了这一台、其他设备未变」; 末行 `SIM_DELETED`。
  python3 validation_root_helper.py sys-snapshot --run-dir <run> --expect-fingerprint <hfp1:…> --phase before|after --pattern <glob>…
      Xcode 自写系统临时目录(Darwin 用户临时目录, `getconf DARWIN_USER_TEMP_DIR`; 或 --temp-dir)顶层匹配项的前后快照, 写
      <run>/.lybra-vr/xcode-side-effects.json; after 列出新增 / 删除 / 变更(系统副作用: 不删除、不冒充 run 产物), 退出码 0。
  三个 sim-* 与 sys-snapshot 全部 fail-closed: 退出码 3 = 拒(DENY 行给原因), 2 = 用法或环境错。

  AIPOS-F197 候选源码送达核对(源码由治理根所在机 `git -C <候选仓> archive --prefix=src/ <候选> | … tar -x -C <run>` 送入, 完整命令由产品铸):
  python3 - src-verify --run-dir <run> --candidate <候选 sha> --expect-tree <候选 tree> --expect-fingerprint <hfp1:…> --seal <vrs1:…>
      按 git 规则对 <run>/src 算 tree 指纹(根下 .git 不计), 须 = 候选 tree(混入改动 / 多出缺文件 / 错版本 = 拒); 证据追加
      <run>/.lybra-vr/src-verify.jsonl; 末行 `SRC_OK …` + 退出码 0 = 送达树即候选; 其余一律视为未送达。

  AIPOS-F200 远端 run 证据取回(审计 run 在目标主机时; 完整命令由产品铸: 开工稿「验证卡运行证据步骤」/ 章程验证根节):
  python3 - evidence-manifest --run-dir <run> --candidate <候选 sha> --expect-fingerprint <hfp1:…> --include <证据目录>… --skip-ext <扩展名>…
          --max-file-bytes <n> --max-total-bytes <n> --max-files <n> --seal <vre1:…>
      列 run 目录内声明证据目录下的文件(相对路径 / 大小 / sha256)+ 主机指纹 + 封签, 写 <run>/.lybra-vr/evidence-manifest.json;
      软链 / 非普通文件 / 超限 = 拒; 代码文件扩展名不取回(记 skipped)。末行 `EVIDENCE_OK manifest=… sha256=…` + 退出码 0。
  python3 - evidence-bundle --run-dir <run> --expect-fingerprint <hfp1:…>
      只读: 核清单(形 / 封签 / run 目录 / 指纹)与清单内每个文件(不跟软链、真实路径在 run 内、大小与 sha256 一致), 全过才向 stdout
      写 tar 流(manifest.json + files/<相对路径>); 由治理根所在机 `lybra project validation-root evidence-fetch` 经 ssh 别名调用。

  AIPOS-F289 跨机运行证据唯一写法(审计 run 在目标主机时; 完整执行行由产品铸: 开工稿「验证卡运行证据步骤」⑥):
  python3 - run-cmd --run-dir <run> --expect-fingerprint <hfp1:…> --name cmd-<n> --command <卡面命令渲染后原文>
      cwd = 本 run 目录, /bin/sh -c 原样执行; 日志 <run>/logs/<名>.log, 退出码与日志 sha256 追加 <run>/.lybra-vr/evidence-commands.jsonl;
      末行 `CMD_ENTRY {…}` = 报告「独立运行证据」节该条(command / run_id / run_dir / exit_code / log_path / log_sha256)。之后照常
      evidence-manifest → 治理根所在机 evidence-fetch。

  AIPOS-F291 能力卡交付物验证(只对带 requires_capabilities 的卡; 完整命令由产品铸: 执行开工稿「交付物哈希」节 / 审计开工稿「交付物验证」):
  python3 - deliverable-digest --run-dir <执行 run> --expect-fingerprint <hfp1:…> --artifact <run 内相对路径>
      执行体在自己 run 内算交付物摘要(文件 = 字节 sha256; 目录 = 排序清单行的 sha256, 软链按目标文本计入、逃出即拒), 记
      <run>/.lybra-vr/deliverables.jsonl; 末行 `DELIVERABLE_ENTRY {…}` = 交回报告「交付物哈希」节该条。
  python3 - deliverable-pull --run-dir <审计 run> --expect-fingerprint <hfp1:…> --source-run-dir <执行 run> --artifact <相对路径>
          --expect-sha256 <交回声明> --item <序号>
      审计在同一主机把执行 run 内交付物复制进本 run 的 deliverables/<序号>/(摘要 = 交回声明才复制, 复制后再核); 每次都记
      <本 run>/.lybra-vr/deliverables.jsonl; 不一致 = DENY [DELIVERABLE_SHA_MISMATCH](FAIL 线索)。

  AIPOS-F331 临时目录清单与清理(计划由治理根侧 `lybra project scratch` 产出, 经 ssh 送入标准输入; 只认已声明的根):
  scratch-scan | scratch-inspect | scratch-usage | scratch-hash | scratch-delete --expect-fingerprint <hfp1:…>
      scan / inspect / usage(AIPOS-F332: 只问哪些进程在用给定目录)只读; delete 逐项按计划里的内容指纹复核后删除: 逐级以目录描述符打开, 不跟符号链接、不跨文件系统、只删复核时
      看见的条目; 任何不符 = 跳过。计划带 parts(AIPOS-F346)= 只清条目里的这几部分, 逐部分复核, 构建副本删前重读两份、删后确认保留副本还在;
      hash 只读, 算点到的文件的 SHA-256。结果逐行 JSON, 末行 {"done": 项数}(没有末行 = 中途断了, 未回报的项按未知处理)。
  scratch-refs | scratch-find --expect-fingerprint <hfp1:…>
      AIPOS-F350 只读: refs = 启动配置(systemd / cron / 脚本等)里写到了哪些目录, 只回名字和来源, 不回内容; find = 在另一台主机的保留位置找同样大小的包。
  scratch-manifest | scratch-pack | scratch-restore --expect-fingerprint <hfp1:…>
      AIPOS-F339 归档与恢复: manifest / pack 只读(逐项清单 / 分段打包, 可从任一段接着打); restore 只写进空目录, 复核一致才改名到位。

判定(全部 fail-closed):
  1. 本机指纹 = --expect-fingerprint, 否则 HOST_FINGERPRINT_MISMATCH(跨机调用核对);
  2. run 目录与目标须为规范绝对路径(无 `..` / `.` / 重复斜杠), 否则 PATH_NOT_CANONICAL;
  3. run 目录的真实路径须与其字面一致(验证根自身不得含符号链接), 否则 RUN_DIR_SYMLINK;
  4. 目标的真实路径(已存在的最长前缀取 realpath, 其余按字面接上)须在 run 目录内, 否则 SYMLINK_ESCAPE / OUTSIDE_RUN_DIR。
init-run 另判(全部 fail-closed, 任一不合 = 零 mkdir):
  5. --seal = 产品按 (base, run 目录, 指纹, 到期) 铸的完整性封印(init_seal), 改任一参数 = INIT_SEAL_MISMATCH(命令须原样取自产品;
     审计实例的命令只含审计卡目录链, 改卡段建执行卡层即封印不符);
  6. run 目录须恰为 <base>/<卡段>/<run 段>(INIT_CHAIN_INVALID); 到期(--expires-at 已过)= DECLARATION_EXPIRED;
  7. 链上已存在各级不得是符号链接(CHAIN_SYMLINK)/ 非目录(CHAIN_NOT_DIRECTORY), 最近已存在祖先真实路径 = 字面;
     base 及以下已存在的级属主须为当前用户(CHAIN_NOT_OWNED); 最近已存在祖先须当前用户可写(ANCESTOR_NOT_WRITABLE, 禁 sudo)。
  run 已结束 / 声明已撤销只在治理根侧可知: 产品对非活动 run 不铸命令(VR_STATE_CONFLICT), 已铸命令在收口后建出的空目录
  也不可写(write-boundary 判 RUN_NOT_ACTIVE / DECLARATION_REVOKED)。
"""
from __future__ import annotations

import argparse
import calendar
import errno
import fnmatch
import gzip
import hashlib
import json
import os
import platform
import plistlib
import posixpath
import pwd
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import time
import unicodedata
import zlib
from typing import Any

FINGERPRINT_SCHEME = "hfp1"
_FINGERPRINT_RE = re.compile(r"^hfp1:[0-9a-f]{32}$")
_LINUX_MACHINE_ID_FILES = ("/etc/machine-id", "/var/lib/dbus/machine-id")
_DARWIN_UUID_RE = re.compile(r'"IOPlatformUUID"\s*=\s*"([^"]+)"')
_SEAL_RE = re.compile(r"^vri1:[0-9a-f]{32}$")
_ISO_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
INIT_EVIDENCE = ".lybra-vr/init-run.jsonl"
EXIT_ALLOW, EXIT_ERROR, EXIT_DENY, EXIT_CHANGED = 0, 2, 3, 4
# AIPOS-F194: 本 run 专用模拟器(值 = roles.schema write_boundary.validation_root.ios_simulator 同名键; 本文件在目标主机脱离产品运行,
# 不读 schema, 两处一致由测试 test_aipos_f194 断言)
SIM_NAME_TEMPLATE = "lybra-{task_id}-{run_id}"
SIM_DEVICES_REL = "Library/Developer/CoreSimulator/Devices"
SIM_EVIDENCE = ".lybra-vr/simulator.json"
SIDE_EVIDENCE = ".lybra-vr/xcode-side-effects.json"
SIM_EVIDENCE_SCHEMA = "lybra-vr-sim-v1"
SIDE_EVIDENCE_SCHEMA = "lybra-vr-side-v1"
_UDID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")
SIMCTL_TIMEOUT_SECONDS = 600


class HostIdentityError(RuntimeError):
    """本机机器标识读不出(fail-closed: 不以主机名凑指纹)。"""


# ---------------------------------------------------------------------------
# 主机身份(唯一实现)
# ---------------------------------------------------------------------------

def host_label() -> str:
    """本机主机名标签(短名小写; 只作人读与本机判定, 身份以指纹为准)。"""
    return socket.gethostname().split(".")[0].strip().lower()


def machine_id() -> str:
    """本机机器标识: Linux = /etc/machine-id(或 dbus 副本); macOS = IOPlatformUUID(ioreg 只读查询)。读不出 = HostIdentityError。"""
    system = platform.system()
    if system == "Darwin":
        try:
            proc = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HostIdentityError(f"ioreg 查询 IOPlatformUUID 失败: {exc}") from exc
        match = _DARWIN_UUID_RE.search(proc.stdout or "")
        if proc.returncode != 0 or not match:
            raise HostIdentityError(f"ioreg 输出无 IOPlatformUUID(退出码 {proc.returncode})")
        return match.group(1).strip().lower()
    for candidate in _LINUX_MACHINE_ID_FILES:
        try:
            with open(candidate, encoding="utf-8") as handle:
                value = handle.read().strip().lower()
        except OSError:
            continue
        if value:
            return value
    raise HostIdentityError(f"本机({system})无可读机器标识({', '.join(_LINUX_MACHINE_ID_FILES)} / IOPlatformUUID)")


def host_fingerprint(machine: str | None = None) -> str:
    """主机指纹 = hfp1:<sha256('lybra-host-fingerprint-v1:' + 机器标识) 前 32 位>。machine 缺省 = 本机 machine_id()。
    不含主机名(主机名会变), 不泄露机器标识原文。"""
    value = (machine if machine is not None else machine_id()).strip().lower()
    if not value:
        raise HostIdentityError("机器标识为空")
    digest = hashlib.sha256(f"lybra-host-fingerprint-v1:{value}".encode("utf-8")).hexdigest()[:32]
    return f"{FINGERPRINT_SCHEME}:{digest}"


def is_fingerprint(value: Any) -> bool:
    return isinstance(value, str) and bool(_FINGERPRINT_RE.match(value))


# ---------------------------------------------------------------------------
# 路径判定(字面 + 真实路径; 治理根侧本机判定与主机侧同一实现)
# ---------------------------------------------------------------------------

def canonical_problem(path: str) -> str | None:
    """规范绝对路径判据: 绝对、无 `..` / `.` 段、无重复斜杠、无结尾斜杠(根除外)、无控制字符。返回问题原文或 None。"""
    text = str(path or "")
    if not text.startswith("/"):
        return f"须为绝对路径: {text!r}"
    if any(ord(ch) < 32 for ch in text):
        return f"含控制字符: {text!r}"
    if text != "/" and text.endswith("/"):
        return f"结尾不得带斜杠: {text!r}"
    if "//" in text:
        return f"含重复斜杠: {text!r}"
    parts = text.split("/")[1:]
    if any(p in ("..", ".") for p in parts):
        return f"含 `..` 或 `.` 段(路径穿越): {text!r}"
    if posixpath.normpath(text) != text:
        return f"非规范路径(normpath = {posixpath.normpath(text)!r}): {text!r}"
    return None


def is_within(path: str, root: str) -> bool:
    """字面包含(按段): path == root 或 path 以 root + '/' 起头。"""
    root = root.rstrip("/") or "/"
    return path == root or path.startswith(root + "/") or root == "/"


def real_target(path: str) -> str:
    """目标真实路径: 已存在的最长前缀取 os.path.realpath(解符号链接), 其余段按字面接上(待建文件)。"""
    head, tail = path, []
    while head != "/" and not os.path.lexists(head):
        head, name = posixpath.split(head)
        tail.insert(0, name)
    base = os.path.realpath(head)
    return posixpath.join(base, *tail) if tail else base


def judge_realpath(run_dir: str, target: str) -> dict[str, Any]:
    """本机 realpath 判定(主机侧 check 与治理根侧本机判定同一实现)。返回 {allowed, code, reason, real_target, real_run_dir}。"""
    for label, value in (("run 目录", run_dir), ("目标", target)):
        problem = canonical_problem(value)
        if problem:
            return {"allowed": False, "code": "PATH_NOT_CANONICAL", "reason": f"{label}{problem}", "real_target": None, "real_run_dir": None}
    if not is_within(target, run_dir):
        return {"allowed": False, "code": "OUTSIDE_RUN_DIR", "reason": f"目标 {target} 不在本 run 目录 {run_dir} 内",
                "real_target": None, "real_run_dir": None}
    real_run = real_target(run_dir)
    if real_run != run_dir:
        return {"allowed": False, "code": "RUN_DIR_SYMLINK",
                "reason": f"run 目录 {run_dir} 的真实路径为 {real_run}(验证根路径含符号链接, fail-closed 拒)",
                "real_target": None, "real_run_dir": real_run}
    resolved = real_target(target)
    if not is_within(resolved, real_run):
        return {"allowed": False, "code": "SYMLINK_ESCAPE",
                "reason": f"目标 {target} 的真实路径 {resolved} 逃出 run 目录 {real_run}(符号链接逃逸)",
                "real_target": resolved, "real_run_dir": real_run}
    return {"allowed": True, "code": "OK", "reason": f"目标真实路径 {resolved} 在 run 目录 {real_run} 内",
            "real_target": resolved, "real_run_dir": real_run}


# ---------------------------------------------------------------------------
# 系统服务副作用核验: 前后清单
# ---------------------------------------------------------------------------

def snapshot(paths: list[str]) -> dict[str, Any]:
    """只读列出各目录下文件 {目录: {相对路径: [大小, mtime 整秒]}}; 目录不存在 = null(如实记)。不跟随符号链接。"""
    out: dict[str, Any] = {}
    for root in paths:
        root = os.path.expanduser(root)
        if not os.path.isdir(root):
            out[root] = None
            continue
        entries: dict[str, list[int]] = {}
        for current, dirs, files in os.walk(root, followlinks=False):
            dirs.sort()
            for name in sorted(files):
                full = os.path.join(current, name)
                try:
                    st = os.lstat(full)
                except OSError as exc:
                    entries[os.path.relpath(full, root)] = [-1, -1]
                    sys.stderr.write(f"snapshot: {full} 不可读({exc}), 记 -1\n")
                    continue
                entries[os.path.relpath(full, root)] = [int(st.st_size), int(st.st_mtime)]
        out[root] = entries
    return out


def compare(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for root in sorted(set(before) | set(after)):
        b, a = before.get(root), after.get(root)
        if b is None and a is None:
            continue
        if b is None or a is None:
            lines.append(f"{root}: 目录{'新出现' if b is None else '消失'}")
            b, a = b or {}, a or {}
        for rel in sorted(set(a) - set(b)):
            lines.append(f"+ {root}/{rel}")
        for rel in sorted(set(b) - set(a)):
            lines.append(f"- {root}/{rel}")
        for rel in sorted(set(a) & set(b)):
            if a[rel] != b[rel]:
                lines.append(f"~ {root}/{rel}")
    return lines


# ---------------------------------------------------------------------------
# AIPOS-F191 目录链初始化(init-run): 只建空目录, 逐级拒软链与越界
# ---------------------------------------------------------------------------

def init_seal(base: str, run_dir: str, fingerprint: str, expires_at: str) -> str:
    """init-run 命令的完整性封印(治理根侧铸命令与主机侧核对同一实现): vri1:<sha256 前 32 位>。
    无密钥 = 只防手改参数(命令须原样取自产品), 不是凭据。"""
    payload = "\n".join(("lybra-vr-init-v1", base, run_dir, fingerprint, expires_at))
    return "vri1:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def plan_init_chain(base: str, run_dir: str) -> dict[str, Any]:
    """只读规划目录链: {ok, code, reason, existing: [...], missing: [...], ancestor}。逐级(自 / 起)lstat:
    已存在的级不得是符号链接 / 非目录; base 及以下已存在的级属主须为当前用户; 第一个缺失级之上的最近已存在祖先真实路径须 = 字面
    且当前用户可写可进(只在有缺失级时要求)。"""
    def deny(code: str, reason: str) -> dict[str, Any]:
        return {"ok": False, "code": code, "reason": reason, "existing": [], "missing": [], "ancestor": None}

    for label, value in (("base", base), ("run 目录", run_dir)):
        problem = canonical_problem(value)
        if problem:
            return deny("PATH_NOT_CANONICAL", f"{label}{problem}")
    rel = run_dir[len(base):].lstrip("/").split("/") if is_within(run_dir, base) and run_dir != base else []
    if base == "/" or len(rel) != 2 or not all(rel):
        return deny("INIT_CHAIN_INVALID", f"run 目录 {run_dir} 须恰为 <base>/<卡段>/<run 段>(base = {base})")
    parts = run_dir.split("/")[1:]
    chain = ["/" + "/".join(parts[:i]) for i in range(1, len(parts) + 1)]
    existing: list[str] = []
    missing: list[str] = []
    uid = os.getuid() if hasattr(os, "getuid") else None
    for path in chain:
        if missing:
            missing.append(path)
            continue
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            missing.append(path)
            continue
        except OSError as exc:
            return deny("CHAIN_UNREADABLE", f"{path} 无法检查({exc})")
        if os.path.islink(path):
            return deny("CHAIN_SYMLINK", f"{path} 是符号链接(目录链各级不得是软链, 防越界逃逸)")
        if not os.path.isdir(path):
            return deny("CHAIN_NOT_DIRECTORY", f"{path} 已存在但不是目录")
        if uid is not None and is_within(path, base) and st.st_uid != uid:
            return deny("CHAIN_NOT_OWNED", f"{path} 已存在但属主 uid={st.st_uid} ≠ 当前用户 uid={uid}(不接管他人目录)")
        existing.append(path)
    ancestor = existing[-1] if existing else "/"
    if missing:
        real = os.path.realpath(ancestor)
        if real != ancestor:
            return deny("CHAIN_SYMLINK", f"最近已存在祖先 {ancestor} 的真实路径为 {real}(路径含符号链接)")
        if not os.access(ancestor, os.W_OK | os.X_OK):
            return deny("ANCESTOR_NOT_WRITABLE",
                        f"最近已存在祖先 {ancestor} 当前用户不可写——需要提权的位置不能做验证根; 出口: 请顾问把声明 base 改到当前用户可写的位置"
                        "(revoke 后重新 declare), 禁 sudo / 禁换路径自建")
    return {"ok": True, "code": "OK", "reason": "", "existing": existing, "missing": missing, "ancestor": ancestor}


def init_run(base: str, run_dir: str) -> dict[str, Any]:
    """按 plan_init_chain 只用 mkdir(0700)建缺失级; 每建一级立即 lstat 复核(非目录 / 软链 = 中止)。
    返回 {ok, code, reason, created, existing, modes}。不写任何文件(证据由调用方写进 run 目录内)。"""
    plan = plan_init_chain(base, run_dir)
    if not plan["ok"]:
        return {**plan, "created": [], "modes": {}}
    created: list[str] = []
    for path in plan["missing"]:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass  # 并发已建: 下行 lstat 复核决定合规与否(不计入本次新建, 不改其权限)
        except OSError as exc:
            return {**plan, "ok": False, "code": "MKDIR_FAILED", "reason": f"mkdir {path} 失败({exc}); 已建 {created}", "created": created,
                    "modes": {}}
        else:
            created.append(path)
        if os.path.islink(path) or not os.path.isdir(path):
            return {**plan, "ok": False, "code": "CHAIN_SYMLINK", "reason": f"{path} 建后复核不是真实目录(并发替换?), 中止; 已建 {created}",
                    "created": created, "modes": {}}
        if path in created:
            os.chmod(path, 0o700)  # mkdir 的 mode 受 umask 影响; 新建级一律 0700
    existing = plan["existing"] + [p for p in plan["missing"] if p not in created]
    modes = {p: oct(os.lstat(p).st_mode & 0o7777) for p in [*existing, *created] if is_within(p, base)}
    return {**plan, "existing": existing, "created": created, "modes": modes}


# ---------------------------------------------------------------------------
# AIPOS-F197 件④: 候选源码送达核对(src-verify): run 目录内 src/ 的 git tree 指纹 = 候选 tree(不含未提交改动 / 错版本)
# ---------------------------------------------------------------------------

SRC_DIR_NAME = "src"
SRC_EVIDENCE = ".lybra-vr/src-verify.jsonl"
_SRC_SEAL_RE = re.compile(r"^vrs1:[0-9a-f]{32}$")
_TREE_RE = re.compile(r"^[0-9a-f]{40}$")


def src_seal(run_dir: str, candidate: str, tree: str, fingerprint: str) -> str:
    """src-verify 命令的完整性封印(治理根侧铸命令与主机侧核对同一实现; 同 init_seal: 无密钥, 只防手改参数)。"""
    payload = "\n".join(("lybra-vr-src-v1", run_dir, candidate, tree, fingerprint))
    return "vrs1:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _git_object(kind: bytes, data: bytes) -> str:
    return hashlib.sha1(kind + b" " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()


def git_tree_hash(root: str) -> dict[str, Any]:
    """目录树按 git 规则算 tree 指纹(纯标准库, 目标主机零安装): 普通文件 = blob(100644, 属主可执行 = 100755), 符号链接 = blob(链接目标,
    120000), 目录 = 子 tree(40000; 空目录 git 不记, 跳过); 条目按 git 序(目录名按「名/」比较)。根下 `.git` 不计入(记 git_dir_present)。
    其他类型(设备 / fifo / socket)= problems(fail-closed)。返回 {tree, files, symlinks, git_dir_present, problems}。"""
    import stat as stat_mod

    out: dict[str, Any] = {"tree": None, "files": 0, "symlinks": 0, "git_dir_present": False, "problems": []}

    def tree_of(directory: str, top: bool) -> str | None:
        entries: list[tuple[bytes, bytes, str]] = []
        for name in os.listdir(directory):
            if top and name == ".git":
                out["git_dir_present"] = True
                continue
            path = os.path.join(directory, name)
            st = os.lstat(path)
            raw = os.fsencode(name)
            if stat_mod.S_ISLNK(st.st_mode):
                entries.append((raw, b"120000", _git_object(b"blob", os.fsencode(os.readlink(path)))))
                out["symlinks"] += 1
            elif stat_mod.S_ISDIR(st.st_mode):
                sub = tree_of(path, False)
                if sub is not None:
                    entries.append((raw + b"/", b"40000", sub))
            elif stat_mod.S_ISREG(st.st_mode):
                with open(path, "rb") as handle:
                    data = handle.read()
                entries.append((raw, b"100755" if st.st_mode & stat_mod.S_IXUSR else b"100644", _git_object(b"blob", data)))
                out["files"] += 1
            else:
                out["problems"].append(f"{path}: 非普通文件 / 目录 / 符号链接(mode {oct(st.st_mode)})")
        if not entries:
            return None
        entries.sort(key=lambda e: e[0])
        body = b"".join(mode + b" " + (name[:-1] if name.endswith(b"/") else name) + b"\0" + bytes.fromhex(sha)
                        for name, mode, sha in entries)
        return _git_object(b"tree", body)

    out["tree"] = tree_of(root, True) or _git_object(b"tree", b"")
    return out


def _src_verify_cli(args: argparse.Namespace) -> int:
    """src-verify: 核本 run 的 src/ = 候选 tree(封印核参数 → run 目录合规 → 算 tree → 比对), 证据追加 run 目录 .lybra-vr/src-verify.jsonl。"""
    if not _SRC_SEAL_RE.match(args.seal or "") or not _TREE_RE.match(args.expect_tree or "") or not _TREE_RE.match(args.candidate or ""):
        print("DENY [SRC_SEAL_MISMATCH] --seal / --expect-tree / --candidate 形不合(命令须原样取自产品)")
        return EXIT_DENY
    if src_seal(args.run_dir, args.candidate, args.expect_tree, args.expect_fingerprint) != args.seal:
        print("DENY [SRC_SEAL_MISMATCH] 参数与产品铸的封印不符(run 目录 / 候选 / 期望 tree / 指纹被改动; 命令须原样取自产品)")
        return EXIT_DENY
    problem = _run_dir_problem(args.run_dir, SRC_EVIDENCE)
    if problem:
        print(f"DENY {problem}")
        return EXIT_DENY
    src = posixpath.join(args.run_dir, SRC_DIR_NAME)
    verdict = judge_realpath(args.run_dir, src)
    if not verdict["allowed"]:
        print(f"DENY [{verdict['code']}] {verdict['reason']}")
        return EXIT_DENY
    if os.path.islink(src) or not os.path.isdir(src):
        print(f"DENY [SRC_MISSING] {src} 不存在或不是真实目录(先按开工稿运行候选源码送达命令)")
        return EXIT_DENY
    got = git_tree_hash(src)
    ok = not got["problems"] and got["tree"] == args.expect_tree
    record = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "host": host_label(), "fingerprint": args.expect_fingerprint,
              "run_dir": args.run_dir, "src": src, "candidate": args.candidate, "expect_tree": args.expect_tree, "actual_tree": got["tree"],
              "files": got["files"], "symlinks": got["symlinks"], "git_dir_present": got["git_dir_present"], "problems": got["problems"],
              "ok": ok}
    evidence = posixpath.join(args.run_dir, SRC_EVIDENCE)
    try:
        os.makedirs(posixpath.dirname(evidence), mode=0o700, exist_ok=True)
        with open(evidence, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    except OSError as exc:
        print(f"ERROR [SRC_EVIDENCE_UNWRITABLE] {evidence}: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if not ok:
        why = "; ".join(got["problems"]) if got["problems"] else (
            f"送达树 tree={got['tree']} ≠ 候选 {args.candidate} 的 tree {args.expect_tree}(混入未提交改动 / 多出或缺文件 / 送错版本)")
        print(f"DENY [SRC_TREE_MISMATCH] {why}; 证据 {evidence}; 出口: 删掉 {src} 后按产品给的送达命令重送(禁手改 src 凑指纹)")
        return EXIT_DENY
    print(f"SRC_OK candidate={args.candidate} tree={got['tree']} files={got['files']} evidence={evidence}")
    return EXIT_ALLOW


# ---------------------------------------------------------------------------
# AIPOS-F200 远端 run 证据清单(evidence-manifest)与只读打包(evidence-bundle): 审计 run 在目标主机时, 治理根所在机经声明 ssh 别名
# 取回清单内证据到审计报告落点副本, 裁决入口对副本做与本机 run 同一核对(清单 / 封签 / 副本核对 = 本节 + validation_root.evidence_copy_check)
# ---------------------------------------------------------------------------

EVIDENCE_MANIFEST = ".lybra-vr/evidence-manifest.json"
EVIDENCE_SCHEMA = "lybra-vr-evidence-v1"
_EVIDENCE_SEAL_RE = re.compile(r"^vre1:[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
EVIDENCE_MANIFEST_KEYS = ("schema", "at", "host", "fingerprint", "run_dir", "task_id", "run_id", "candidate", "include", "skip_ext", "limits",
                          "seal", "files", "skipped", "total_bytes")
EVIDENCE_LIMIT_KEYS = ("max_file_bytes", "max_total_bytes", "max_files")


def evidence_seal(run_dir: str, candidate: str, fingerprint: str, include: list[str], skip_ext: list[str], limits: dict[str, int]) -> str:
    """evidence-manifest 命令的完整性封印(治理根侧铸命令、主机侧核对、取回与裁决入口复核同一实现; 同 init_seal: 无密钥, 只防手改参数)。"""
    payload = "\n".join(("lybra-vr-evidence-v1", run_dir, candidate, fingerprint, ",".join(include), ",".join(skip_ext),
                         *(str(limits.get(k)) for k in EVIDENCE_LIMIT_KEYS)))
    return "vre1:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def evidence_rel_problem(rel: Any, include: list[str]) -> str | None:
    """清单内相对路径判据(主机侧打包与治理根侧副本核对同一实现): 规范相对路径、落在声明证据目录内、不是清单自身。"""
    if not isinstance(rel, str) or not rel or rel.startswith("/"):
        return f"清单路径 {rel!r} 须为相对路径"
    problem = canonical_problem("/" + rel)
    if problem:
        return f"清单路径 {rel!r} 不规范({problem})"
    if rel == EVIDENCE_MANIFEST:
        return f"清单路径 {rel!r} 是清单自身"
    if not any(is_within("/" + rel, "/" + d) and rel != d for d in include):
        return f"清单路径 {rel!r} 不在证据目录 {include} 内(越界)"
    return None


def evidence_manifest_problems(manifest: Any, *, run_dir: str, fingerprint: str) -> list[str]:
    """清单形 + 封签自洽 + run 目录 / 主机指纹核对(主机侧打包与治理根侧副本核对同一实现)。返回问题原文(空 = 通过)。"""
    if not isinstance(manifest, dict) or set(manifest) != set(EVIDENCE_MANIFEST_KEYS):
        keys = sorted(manifest) if isinstance(manifest, dict) else type(manifest).__name__
        return [f"证据清单键须恰为 {list(EVIDENCE_MANIFEST_KEYS)}, 实为 {keys}"]
    problems: list[str] = []
    if manifest["schema"] != EVIDENCE_SCHEMA:
        problems.append(f"证据清单 schema={manifest['schema']!r} ≠ {EVIDENCE_SCHEMA}")
    include, skip_ext, limits = manifest["include"], manifest["skip_ext"], manifest["limits"]
    if (not isinstance(include, list) or not all(isinstance(d, str) and d for d in include) or not isinstance(skip_ext, list)
            or not all(isinstance(e, str) for e in skip_ext) or not isinstance(limits, dict) or set(limits) != set(EVIDENCE_LIMIT_KEYS)
            or not all(isinstance(limits[k], int) and not isinstance(limits[k], bool) and limits[k] > 0 for k in EVIDENCE_LIMIT_KEYS)):
        return problems + ["证据清单 include / skip_ext / limits 形不合"]
    for key, want in (("run_dir", run_dir), ("fingerprint", fingerprint)):
        if manifest[key] != want:
            problems.append(f"证据清单 {key}={manifest[key]!r} ≠ {want!r}")
    candidate = manifest["candidate"]
    if not isinstance(candidate, str) or not _TREE_RE.match(candidate):
        problems.append(f"证据清单 candidate={candidate!r} 不是 40 位 sha")
    elif manifest["seal"] != evidence_seal(manifest["run_dir"], candidate, manifest["fingerprint"], include, skip_ext, limits):
        problems.append("证据清单封签不符(run 目录 / 候选 / 主机指纹 / 证据目录 / 上限被改动; 清单须由产品铸的 evidence-manifest 命令生成)")
    files = manifest["files"]
    if not isinstance(files, list):
        return problems + ["证据清单 files 须为列表"]
    seen: set[str] = set()
    total = 0
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "size", "sha256"}:
            problems.append(f"证据清单条目 {item!r} 键须恰为 path / size / sha256")
            continue
        rel_problem = evidence_rel_problem(item["path"], include)
        if rel_problem:
            problems.append(rel_problem)
            continue
        if item["path"] in seen:
            problems.append(f"清单路径 {item['path']!r} 重复")
        seen.add(item["path"])
        if not isinstance(item["size"], int) or isinstance(item["size"], bool) or item["size"] < 0 or not _SHA256_RE.match(str(item["sha256"])):
            problems.append(f"清单条目 {item['path']!r} size / sha256 形不合")
            continue
        if item["size"] > limits["max_file_bytes"]:
            problems.append(f"清单条目 {item['path']!r} 大小 {item['size']} 超单文件上限 {limits['max_file_bytes']}")
        total += item["size"]
    if len(files) > limits["max_files"]:
        problems.append(f"清单文件数 {len(files)} 超上限 {limits['max_files']}")
    if total > limits["max_total_bytes"] or manifest["total_bytes"] != total:
        problems.append(f"清单总字节 {total}(自述 {manifest['total_bytes']!r})超上限 {limits['max_total_bytes']} 或自述不符")
    return problems


def _read_nofollow(path: str) -> bytes:
    """只读一个普通文件(O_NOFOLLOW: 末段是符号链接 = OSError; 非普通文件 = OSError)。"""
    import stat as stat_mod

    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not stat_mod.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} 不是普通文件")
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def build_evidence_manifest(run_dir: str, *, candidate: str, fingerprint: str, include: list[str], skip_ext: list[str],
                            limits: dict[str, int]) -> dict[str, Any]:
    """在本机列 run 目录内声明证据目录(include)下的文件(相对路径 / 大小 / sha256)。符号链接 / 非普通文件 / 越界 / 超限 = 拒(fail-closed);
    扩展名在 skip_ext(治理仓代码文件黑名单)的文件不取回, 记入 skipped(裁决入口引用它即「不在清单内」拒)。返回 {ok, code, reason, manifest}。"""
    import stat as stat_mod

    def deny(code: str, reason: str) -> dict[str, Any]:
        return {"ok": False, "code": code, "reason": reason, "manifest": None}

    parts = run_dir.rstrip("/").split("/")
    files: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    total = 0
    for rel_dir in include:
        problem = canonical_problem("/" + rel_dir) if rel_dir and not rel_dir.startswith("/") else f"证据目录 {rel_dir!r} 须为相对路径"
        if problem:
            return deny("EVIDENCE_PATH_INVALID", f"证据目录 {rel_dir!r}: {problem}")
        top = posixpath.join(run_dir, rel_dir)
        if not os.path.lexists(top):
            continue
        verdict = judge_realpath(run_dir, top)
        if not verdict["allowed"]:
            return deny("EVIDENCE_SYMLINK" if verdict["code"] in ("SYMLINK_ESCAPE", "RUN_DIR_SYMLINK") else verdict["code"],
                        f"证据目录 {top}: {verdict['reason']}")
        if os.path.islink(top) or not os.path.isdir(top):
            return deny("EVIDENCE_SYMLINK", f"证据目录 {top} 是符号链接或不是目录")
        for current, dirs, names in os.walk(top, followlinks=False):
            dirs.sort()
            for name in [*sorted(dirs), *sorted(names)]:
                full = posixpath.join(current, name)
                st = os.lstat(full)
                rel = full[len(run_dir) + 1:]
                if stat_mod.S_ISLNK(st.st_mode):
                    return deny("EVIDENCE_SYMLINK", f"{full} 是符号链接(证据目录内不得有软链, 防越界取回)")
                if stat_mod.S_ISDIR(st.st_mode):
                    continue
                if not stat_mod.S_ISREG(st.st_mode):
                    return deny("EVIDENCE_NOT_REGULAR", f"{full} 不是普通文件(mode {oct(st.st_mode)})")
                if rel == EVIDENCE_MANIFEST or rel == EVIDENCE_MANIFEST + ".tmp":
                    continue
                ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                if ext and ext in skip_ext:
                    skipped.append({"path": rel, "reason": f"扩展名 .{ext} 属治理仓代码文件黑名单, 不进审计报告落点(须作证据 = 改存为 {name}.txt)"})
                    continue
                if st.st_size > limits["max_file_bytes"]:
                    return deny("EVIDENCE_TOO_LARGE", f"{full} 大小 {st.st_size} 超单文件上限 {limits['max_file_bytes']}"
                                                      "(roles.schema validation_root.run_evidence.max_file_bytes)")
                data = _read_nofollow(full)
                files.append({"path": rel, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
                total += len(data)
                if len(files) > limits["max_files"] or total > limits["max_total_bytes"]:
                    return deny("EVIDENCE_TOO_LARGE", f"证据合计超上限(文件数 {len(files)} / {limits['max_files']}, 字节 {total} / "
                                                      f"{limits['max_total_bytes']}; roles.schema validation_root.run_evidence)")
    files.sort(key=lambda f: f["path"])
    manifest = {"schema": EVIDENCE_SCHEMA, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "host": host_label(),
                "fingerprint": fingerprint, "run_dir": run_dir, "task_id": parts[-2], "run_id": parts[-1], "candidate": candidate,
                "include": list(include), "skip_ext": list(skip_ext), "limits": dict(limits),
                "seal": evidence_seal(run_dir, candidate, fingerprint, include, skip_ext, limits), "files": files, "skipped": skipped,
                "total_bytes": total}
    return {"ok": True, "code": "OK", "reason": "", "manifest": manifest}


def _evidence_limits(args: argparse.Namespace) -> dict[str, int]:
    return {"max_file_bytes": args.max_file_bytes, "max_total_bytes": args.max_total_bytes, "max_files": args.max_files}


def _evidence_manifest_cli(args: argparse.Namespace) -> int:
    """evidence-manifest: 封印核参数 → run 目录合规 → 列证据 → 清单写 <run>/.lybra-vr/evidence-manifest.json; 末行 EVIDENCE_OK。"""
    limits = _evidence_limits(args)
    if (not _EVIDENCE_SEAL_RE.match(args.seal or "") or not _TREE_RE.match(args.candidate or "")
            or any(v <= 0 for v in limits.values())):
        print("DENY [EVIDENCE_SEAL_MISMATCH] --seal / --candidate / 上限形不合(命令须原样取自产品)")
        return EXIT_DENY
    if evidence_seal(args.run_dir, args.candidate, args.expect_fingerprint, args.include, args.skip_ext, limits) != args.seal:
        print("DENY [EVIDENCE_SEAL_MISMATCH] 参数与产品铸的封印不符(run 目录 / 候选 / 指纹 / 证据目录 / 上限被改动; 命令须原样取自产品)")
        return EXIT_DENY
    problem = _run_dir_problem(args.run_dir, EVIDENCE_MANIFEST)
    if problem:
        print(f"DENY {problem}")
        return EXIT_DENY
    result = build_evidence_manifest(args.run_dir, candidate=args.candidate, fingerprint=args.expect_fingerprint, include=args.include,
                                     skip_ext=args.skip_ext, limits=limits)
    if not result["ok"]:
        print(f"DENY [{result['code']}] {result['reason']}")
        return EXIT_DENY
    manifest = result["manifest"]
    problem = _write_json_in_run(args.run_dir, EVIDENCE_MANIFEST, manifest)
    if problem:
        print(f"DENY {problem}")
        return EXIT_DENY
    path = posixpath.join(args.run_dir, EVIDENCE_MANIFEST)
    digest = hashlib.sha256(_read_nofollow(path)).hexdigest()
    for item in manifest["skipped"]:
        print(f"skipped {item['path']}: {item['reason']}")
    print(f"EVIDENCE_OK manifest={path} sha256={digest} files={len(manifest['files'])} bytes={manifest['total_bytes']} "
          f"fingerprint={manifest['fingerprint']}")
    return EXIT_ALLOW


def _evidence_bundle_cli(args: argparse.Namespace) -> int:
    """evidence-bundle(只读): 读本 run 清单 → 清单形 / 封签 / run 目录 / 指纹核对 → 逐个核清单内文件(O_NOFOLLOW、真实路径在 run 内、
    大小与 sha256 = 清单)→ 全部通过才向 stdout 写 tar 流(manifest.json + files/<相对路径>); 任一不过 = stderr 写 DENY、stdout 无输出、退出 3。"""
    import io
    import tarfile

    def deny(code: str, reason: str) -> int:
        print(f"DENY [{code}] {reason}", file=sys.stderr)
        return EXIT_DENY

    problem = _run_dir_problem(args.run_dir, EVIDENCE_MANIFEST)
    if problem:
        return deny("RUN_DIR_INVALID", problem)
    path = posixpath.join(args.run_dir, EVIDENCE_MANIFEST)
    try:
        raw = _read_nofollow(path)
    except FileNotFoundError:
        return deny("EVIDENCE_MANIFEST_MISSING", f"{path} 不存在(先在目标主机运行产品铸的 evidence-manifest 命令生成证据清单)")
    except OSError as exc:
        return deny("EVIDENCE_SYMLINK", f"{path} 读不出或不是普通文件({exc})")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        return deny("EVIDENCE_MANIFEST_INVALID", f"{path} 不是 JSON({exc})")
    problems = evidence_manifest_problems(manifest, run_dir=args.run_dir, fingerprint=args.expect_fingerprint)
    if problems:
        return deny("EVIDENCE_MANIFEST_INVALID", "; ".join(problems))
    payloads: list[tuple[str, bytes]] = []
    for item in manifest["files"]:
        full = posixpath.join(args.run_dir, item["path"])
        verdict = judge_realpath(args.run_dir, full)
        if not verdict["allowed"]:
            return deny("EVIDENCE_SYMLINK", f"{item['path']}: {verdict['reason']}")
        try:
            data = _read_nofollow(full)
        except FileNotFoundError:
            return deny("EVIDENCE_FILE_MISSING", f"清单内文件 {full} 不存在(清单生成后被删)")
        except OSError as exc:
            return deny("EVIDENCE_SYMLINK", f"清单内文件 {full} 是符号链接或不是普通文件({exc})")
        digest = hashlib.sha256(data).hexdigest()
        if len(data) != item["size"] or digest != item["sha256"]:
            return deny("EVIDENCE_FILE_CHANGED", f"清单内文件 {full} 现 sha256={digest[:12]} 大小 {len(data)} ≠ 清单 {item['sha256'][:12]} / "
                                                 f"{item['size']}(清单生成后被改; 重新生成清单须在 run 活动时由产品命令完成)")
        payloads.append((f"files/{item['path']}", data))
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, data in [("manifest.json", raw), *payloads]:
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime, info.type = len(data), 0o600, 0, tarfile.REGTYPE
            tar.addfile(info, io.BytesIO(data))
    sys.stdout.buffer.write(buffer.getvalue())
    sys.stdout.buffer.flush()
    print(f"BUNDLE_OK files={len(payloads)} bytes={manifest['total_bytes']}", file=sys.stderr)
    return EXIT_ALLOW


# ---------------------------------------------------------------------------
# AIPOS-F194 iOS 本 run 专用模拟器: 缺省设备集内本 run 新建一台, 只写该 UDID, 结束删除, 前后比对
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# AIPOS-F289 件②: 跨机运行证据唯一写法——在目标主机本 run 目录内原样执行一条卡面命令, 日志落 run 内证据目录, 退出码与日志 sha256 记证据
# ---------------------------------------------------------------------------

RUN_CMD_LOG_DIR = "logs"
RUN_CMD_EVIDENCE = ".lybra-vr/evidence-commands.jsonl"
#: 报告「独立运行证据」条目键(= transitions candidate_subject.entry_required_fields; 治理根侧 validation_root.evidence_exec_command 铸命令前对表)
RUN_CMD_ENTRY_KEYS = ("command", "run_id", "run_dir", "exit_code", "log_path", "log_sha256")
_RUN_CMD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


#: AIPOS-F336: exit code recorded when --max-seconds stopped the command (same value as run-long's timeout_exit_code)
RUN_CMD_TIMEOUT_EXIT = 124


def _run_cmd_cli(args: argparse.Namespace) -> int:
    """run-cmd: cwd = 本 run 目录, `/bin/sh -c <命令>` 原样执行(stdin = /dev/null), stdout + stderr 写 <run>/logs/<名>.log; 退出码 / 日志 sha256 /
    起止时刻追加 <run>/.lybra-vr/evidence-commands.jsonl; 末两行 `CMD_DONE …` 与 `CMD_ENTRY <报告条目 JSON>`。命令自身失败照记(退出码如实),
    本子命令退出 0 = 已记录; 3 = 拒(run 目录 / 名字 / 落点不合); 2 = 环境错。"""
    if not _RUN_CMD_NAME_RE.match(args.name or ""):
        print(f"DENY [RUN_CMD_NAME_INVALID] --name {args.name!r} 须为字母数字起首、只含字母数字 . _ -、至多 64 字符")
        return EXIT_DENY
    if not str(args.command_text or "").strip():
        print("DENY [RUN_CMD_EMPTY] --command 为空")
        return EXIT_DENY
    rel = posixpath.join(RUN_CMD_LOG_DIR, args.name + ".log")
    for target in (rel, RUN_CMD_EVIDENCE):
        problem = _run_dir_problem(args.run_dir, target)
        if problem:
            print(f"DENY {problem}")
            return EXIT_DENY
    log_path = posixpath.join(args.run_dir, rel)
    os.makedirs(posixpath.dirname(log_path), mode=0o700, exist_ok=True)
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with open(log_path, "wb") as handle:
        child = subprocess.Popen(["/bin/sh", "-c", args.command_text], cwd=args.run_dir, stdin=subprocess.DEVNULL, stdout=handle,
                                 stderr=subprocess.STDOUT, start_new_session=args.max_seconds is not None)
        try:
            code = child.wait(timeout=args.max_seconds)
        except subprocess.TimeoutExpired:  # AIPOS-F336: only this command's own process group is stopped
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            code = RUN_CMD_TIMEOUT_EXIT
    with open(log_path, "rb") as handle:
        digest = hashlib.sha256(handle.read()).hexdigest()
    entry = dict(zip(RUN_CMD_ENTRY_KEYS, (args.command_text, posixpath.basename(args.run_dir), args.run_dir, code, log_path, digest)))
    record = {**entry, "name": args.name, "host": host_label(), "fingerprint": args.expect_fingerprint, "started_at": started,
              "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    evidence = posixpath.join(args.run_dir, RUN_CMD_EVIDENCE)
    os.makedirs(posixpath.dirname(evidence), mode=0o700, exist_ok=True)
    with open(evidence, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    print(f"CMD_DONE name={args.name} exit={code} log={log_path} sha256={digest}")
    print("CMD_ENTRY " + json.dumps(entry, ensure_ascii=False))
    return EXIT_ALLOW


# ---------------------------------------------------------------------------
# AIPOS-F291: 能力卡交付物验证——执行体在自己 run 内算交付物摘要(deliverable-digest), 审计按交回声明的 sha256 把交付物复制进
# 自己 run 的固定子目录(deliverable-pull, 同一主机内), 摘要一致才落副本; 记录写各自 run 的 .lybra-vr/deliverables.jsonl
# ---------------------------------------------------------------------------

DELIVERABLE_DIR = "deliverables"
DELIVERABLE_EVIDENCE = ".lybra-vr/deliverables.jsonl"
#: 交回报告「交付物哈希」节条目键(= transitions candidate_subject.deliverable_checks.entry_fields; 治理根侧读取口对表)
DELIVERABLE_ENTRY_KEYS = ("artifact", "run_id", "sha256")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def deliverable_rel_problem(rel: Any) -> str | None:
    """交付物在 run 内的相对路径: 非空、规范(无 `..` / `.` 段、无重复斜杠、不以斜杠起止)、无控制字符。返回问题原文或 None。"""
    text = str(rel or "")
    if not text or text.startswith("/") or text.endswith("/"):
        return f"须为 run 内非空相对路径(不以 / 起止): {text!r}"
    return canonical_problem("/" + text)


def deliverable_digest(path: str) -> dict[str, Any]:
    """交付物摘要(唯一实现; 执行体 deliverable-digest 与审计 deliverable-pull 同读): 普通文件 = 文件字节 sha256(同 `sha256sum`);
    目录(如应用包)= 按相对路径排序的逐项清单行 `<类型> <可执行位> <相对路径> <文件 sha256 | 链接目标>` 的 sha256。不跟软链: 目录内软链
    按链接目标文本计入, 目标为绝对路径或逃出该目录 = 拒(fail-closed); 其余非普通文件 = 拒。返回 {ok, kind, sha256, files, problem}。"""
    import stat as stat_mod

    try:
        st = os.lstat(path)
    except OSError as exc:
        return {"ok": False, "kind": None, "sha256": None, "files": 0, "problem": f"交付物 {path} 不存在或不可读({exc})"}
    if stat_mod.S_ISLNK(st.st_mode):
        return {"ok": False, "kind": None, "sha256": None, "files": 0, "problem": f"交付物 {path} 本身是符号链接(不跟随)"}
    if stat_mod.S_ISREG(st.st_mode):
        return {"ok": True, "kind": "file", "sha256": hashlib.sha256(_read_nofollow(path)).hexdigest(), "files": 1, "problem": None}
    if not stat_mod.S_ISDIR(st.st_mode):
        return {"ok": False, "kind": None, "sha256": None, "files": 0, "problem": f"交付物 {path} 不是普通文件或目录"}
    lines: list[tuple[str, str]] = []
    for current, dirs, names in os.walk(path, followlinks=False):
        dirs.sort()
        for name in sorted([*dirs, *names]):
            full = posixpath.join(current, name)
            rel = posixpath.relpath(full, path)
            item = os.lstat(full)
            if stat_mod.S_ISLNK(item.st_mode):
                target = os.readlink(full)
                landing = posixpath.normpath(posixpath.join(posixpath.dirname(rel), target))
                if target.startswith("/") or landing == ".." or landing.startswith("../"):
                    return {"ok": False, "kind": "dir", "sha256": None, "files": 0,
                            "problem": f"交付物内 {rel} 是指向 {target!r} 的符号链接(绝对路径或逃出交付物目录, fail-closed)"}
                lines.append((rel, f"l - {rel} {target}"))
            elif stat_mod.S_ISDIR(item.st_mode):
                lines.append((rel, f"d - {rel} -"))
            elif stat_mod.S_ISREG(item.st_mode):
                executable = "x" if item.st_mode & 0o111 else "-"
                lines.append((rel, f"f {executable} {rel} {hashlib.sha256(_read_nofollow(full)).hexdigest()}"))
            else:
                return {"ok": False, "kind": "dir", "sha256": None, "files": 0, "problem": f"交付物内 {rel} 不是普通文件 / 目录 / 符号链接"}
    body = "".join(line + "\n" for _rel, line in sorted(lines))
    return {"ok": True, "kind": "dir", "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "files": sum(1 for _rel, ln in lines if ln.startswith("f ")), "problem": None}


def _append_deliverable_record(run_dir: str, record: dict[str, Any]) -> None:
    evidence = posixpath.join(run_dir, DELIVERABLE_EVIDENCE)
    os.makedirs(posixpath.dirname(evidence), mode=0o700, exist_ok=True)
    with open(evidence, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _deliverable_digest_cli(args: argparse.Namespace) -> int:
    """deliverable-digest(执行体, 在自己 run 内): 算交付物摘要, 记录追加 <run>/.lybra-vr/deliverables.jsonl(op=digest), 末行
    `DELIVERABLE_ENTRY <交回报告条目 JSON>`。退出 0 = 已算; 3 = 拒(路径不合 / 不在 run 内 / 交付物不可摘要)。"""
    problem = deliverable_rel_problem(args.artifact) or _run_dir_problem(args.run_dir, DELIVERABLE_EVIDENCE)
    if problem:
        print(f"DENY [DELIVERABLE_PATH_INVALID] {problem}")
        return EXIT_DENY
    source = posixpath.join(args.run_dir, args.artifact)
    verdict = judge_realpath(args.run_dir, source)
    if not verdict["allowed"]:
        print(f"DENY [{verdict['code']}] 交付物 {verdict['reason']}")
        return EXIT_DENY
    digest = deliverable_digest(source)
    if not digest["ok"]:
        print(f"DENY [DELIVERABLE_UNREADABLE] {digest['problem']}")
        return EXIT_DENY
    entry = dict(zip(DELIVERABLE_ENTRY_KEYS, (args.artifact, posixpath.basename(args.run_dir), digest["sha256"])))
    _append_deliverable_record(args.run_dir, {**entry, "op": "digest", "kind": digest["kind"], "files": digest["files"], "path": source,
                                              "run_dir": args.run_dir, "host": host_label(), "fingerprint": args.expect_fingerprint,
                                              "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    print(f"DELIVERABLE_DIGEST kind={digest['kind']} files={digest['files']} path={source} sha256={digest['sha256']}")
    print("DELIVERABLE_ENTRY " + json.dumps(entry, ensure_ascii=False))
    return EXIT_ALLOW


def _deliverable_pull_cli(args: argparse.Namespace) -> int:
    """deliverable-pull(审计, 在自己 run 内; 与执行 run 同一主机): 核源交付物在执行 run 内(真实路径)、摘要 = 交回声明 sha256, 一致才复制到
    <本 run>/deliverables/<序号>/<交付物末段>(软链按原样复制; 已有旧副本先删), 复制后再核副本摘要; 每次(含不一致)都追加记录
    <本 run>/.lybra-vr/deliverables.jsonl(op=pull)。末行 `DELIVERABLE_OK …` + 退出 0 = 副本可核验; 3 = 拒(不一致记 ok=false, 即 FAIL 线索)。"""
    import shutil

    if not _SHA256_RE.match(str(args.expect_sha256 or "")):
        print(f"DENY [DELIVERABLE_SHA_INVALID] --expect-sha256 {args.expect_sha256!r} 须为 64 位小写十六进制")
        return EXIT_DENY
    if args.item < 1:
        print(f"DENY [DELIVERABLE_ITEM_INVALID] --item {args.item} 须为正整数")
        return EXIT_DENY
    copy_rel = posixpath.join(DELIVERABLE_DIR, str(args.item), posixpath.basename(str(args.artifact or "")))
    problem = (deliverable_rel_problem(args.artifact) or canonical_problem(args.source_run_dir)
               or _run_dir_problem(args.run_dir, DELIVERABLE_EVIDENCE) or _run_dir_problem(args.run_dir, copy_rel))
    if problem:
        print(f"DENY [DELIVERABLE_PATH_INVALID] {problem}")
        return EXIT_DENY
    if is_within(args.source_run_dir, args.run_dir) or is_within(args.run_dir, args.source_run_dir):
        print(f"DENY [DELIVERABLE_PATH_INVALID] 执行 run {args.source_run_dir} 与本 run {args.run_dir} 相互包含")
        return EXIT_DENY
    source = posixpath.join(args.source_run_dir, args.artifact)
    verdict = judge_realpath(args.source_run_dir, source)
    if not verdict["allowed"]:
        print(f"DENY [{verdict['code']}] 执行 run 内交付物 {verdict['reason']}")
        return EXIT_DENY
    copy_path = posixpath.join(args.run_dir, copy_rel)
    record = {"op": "pull", "item": args.item, "artifact": args.artifact, "source_run_dir": args.source_run_dir, "source_path": source,
              "expect_sha256": args.expect_sha256, "copy_path": copy_path, "run_dir": args.run_dir, "run_id": posixpath.basename(args.run_dir),
              "host": host_label(), "fingerprint": args.expect_fingerprint, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    digest = deliverable_digest(source)
    record.update({"source_sha256": digest["sha256"], "kind": digest["kind"], "copy_sha256": None, "ok": False})
    if not digest["ok"] or digest["sha256"] != args.expect_sha256:
        reason = digest["problem"] or f"执行 run 内交付物摘要 {digest['sha256']} ≠ 交回声明 {args.expect_sha256}"
        _append_deliverable_record(args.run_dir, {**record, "problem": reason})
        print(f"DENY [DELIVERABLE_SHA_MISMATCH] {reason}(不取回; 已记 {DELIVERABLE_EVIDENCE})")
        return EXIT_DENY
    parent = posixpath.dirname(copy_path)
    if os.path.lexists(parent):
        shutil.rmtree(parent)
    os.makedirs(parent, mode=0o700)
    if digest["kind"] == "dir":
        shutil.copytree(source, copy_path, symlinks=True)
    else:
        shutil.copy2(source, copy_path, follow_symlinks=False)
    copied = deliverable_digest(copy_path)
    record.update({"copy_sha256": copied["sha256"], "ok": copied["ok"] and copied["sha256"] == args.expect_sha256})
    if not record["ok"]:
        record["problem"] = copied["problem"] or f"副本摘要 {copied['sha256']} ≠ 交回声明 {args.expect_sha256}"
    _append_deliverable_record(args.run_dir, record)
    if not record["ok"]:
        print(f"DENY [DELIVERABLE_COPY_MISMATCH] {record['problem']}")
        return EXIT_DENY
    print(f"DELIVERABLE_OK item={args.item} kind={digest['kind']} copy={copy_path} sha256={copied['sha256']}")
    return EXIT_ALLOW


def is_udid(value: Any) -> bool:
    return isinstance(value, str) and bool(_UDID_RE.match(value))


def sim_name(run_dir: str) -> str:
    """本 run 专用模拟器名 = lybra-<卡ID>-<run-id>(取 run 目录末两段; 声明 ios_simulator.name_template)。"""
    parts = run_dir.rstrip("/").split("/")
    if len(parts) < 3 or not parts[-1] or not parts[-2]:
        raise ValueError(f"run 目录 {run_dir!r} 须为 <base>/<卡ID>/<run-id>")
    return SIM_NAME_TEMPLATE.replace("{task_id}", parts[-2]).replace("{run_id}", parts[-1])


def devices_dir(home: str | None = None) -> str:
    """Xcode 缺省设备集目录 = <用户主目录>/Library/Developer/CoreSimulator/Devices(home 缺省 = 本机 ~)。"""
    return posixpath.join(home if home is not None else os.path.expanduser("~"), SIM_DEVICES_REL)


def devices_listing(path: str) -> dict[str, Any]:
    """Devices 顶层快照(只读, 不跟随符号链接): udids = UDID 形目录名(设备); service = 其余顶层项(如 device_set.plist,
    CoreSimulator 服务维护性写入 = 系统服务副作用){名: [类型, 大小, mtime 整秒]}。目录不存在 = exists false(如实记)。"""
    if not os.path.isdir(path):
        return {"exists": False, "udids": [], "service": {}}
    udids: list[str] = []
    service: dict[str, list[Any]] = {}
    for name in sorted(os.listdir(path)):
        full = os.path.join(path, name)
        st = os.lstat(full)
        kind = "link" if os.path.islink(full) else "dir" if os.path.isdir(full) else "file"
        if kind == "dir" and is_udid(name):
            udids.append(name)
        else:
            service[name] = [kind, int(st.st_size), int(st.st_mtime)]
    return {"exists": True, "udids": udids, "service": service}


def listing_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, list[str]]:
    """两次顶层快照之差: added / removed(UDID), service(服务维护项变化 +/-/~ 名)。"""
    b, a = set(before.get("udids") or []), set(after.get("udids") or [])
    bs, as_ = before.get("service") or {}, after.get("service") or {}
    service = [f"+ {n}" for n in sorted(set(as_) - set(bs))] + [f"- {n}" for n in sorted(set(bs) - set(as_))]
    service += [f"~ {n}" for n in sorted(set(as_) & set(bs)) if as_[n] != bs[n]]
    return {"added": sorted(a - b), "removed": sorted(b - a), "service": service}


def device_plist_name(device_dir: str) -> tuple[str | None, str | None]:
    """读 <设备目录>/device.plist 的 name(plistlib, XML / 二进制均可)。返回 (name, 问题)。"""
    path = os.path.join(device_dir, "device.plist")
    try:
        with open(path, "rb") as handle:
            data = plistlib.load(handle)
    except (OSError, ValueError, plistlib.InvalidFileException) as exc:
        return None, f"{path} 读不出({exc})"
    name = data.get("name") if isinstance(data, dict) else None
    if not isinstance(name, str) or not name:
        return None, f"{path} 无 name 键"
    return name, None


def verify_sim_evidence(evidence: Any, *, run_dir: str, expect_udid: str | None = None, require_deleted: bool = True,
                        current: dict[str, Any] | None = None) -> dict[str, Any]:
    """本 run 专用模拟器证据核对(目标主机 sim-* 与治理根侧 run-finish 同一实现; 只读纯函数)。
    判据: ①证据形 / run 目录 / 名 = lybra-<卡>-<run> / UDID 形与(给出时)= 绑定 UDID; ②建: simctl 退出 0, 建前→建后只多出这一台、
    未少任何一台, device.plist name = 本 run 名; ③(require_deleted)删: simctl 退出 0, 删前有这一台, 删前→删后只少这一台、未多出,
    且删后清单 = 建前清单(其他设备未变); ④(current 给出 = 运行中核验)当前清单 = 建前清单 + 这一台。
    返回 {ok, problems: [...], service: [...](服务维护项变化, 记为系统服务副作用, 不判失败), udid, name}。"""
    problems: list[str] = []
    service: list[str] = []
    if not isinstance(evidence, dict) or evidence.get("schema") != SIM_EVIDENCE_SCHEMA:
        return {"ok": False, "problems": [f"证据不是 {SIM_EVIDENCE_SCHEMA}(须原样取自 helper sim-create 写的 {SIM_EVIDENCE})"], "service": [],
                "udid": None, "name": None}
    try:
        want_name = sim_name(run_dir)
    except ValueError as exc:
        return {"ok": False, "problems": [str(exc)], "service": [], "udid": None, "name": None}
    udid, name = evidence.get("udid"), evidence.get("name")
    if evidence.get("run_dir") != run_dir:
        problems.append(f"证据 run 目录 {evidence.get('run_dir')!r} ≠ 本 run {run_dir}(他 run 的证据)")
    if name != want_name:
        problems.append(f"证据模拟器名 {name!r} ≠ 本 run 名 {want_name}")
    if not is_udid(udid):
        problems.append(f"证据 UDID {udid!r} 不是 UDID(simctl create 未成功或输出不合)")
    elif expect_udid is not None and udid != expect_udid:
        problems.append(f"证据 UDID {udid} ≠ 本 run 绑定的 {expect_udid}(他台 / 他 run 的模拟器)")
    create = evidence.get("create") if isinstance(evidence.get("create"), dict) else None
    if create is None:
        problems.append("证据缺建台记录 create")
        return {"ok": False, "problems": problems, "service": service, "udid": udid, "name": name}
    if create.get("exit") != 0:
        problems.append(f"simctl create 退出码 {create.get('exit')!r}(≠ 0): {str(create.get('stderr') or '').strip()[:300]}")
    d = listing_diff(create.get("before") or {}, create.get("after") or {})
    service += [f"建台 {x}" for x in d["service"]]
    if d["added"] != ([udid] if is_udid(udid) else []):
        problems.append(f"建台前后多出的设备 = {d['added'] or '(无)'}, 应只多出本 run 这一台 {udid}(多出他台 = 拒)")
    if d["removed"]:
        problems.append(f"建台前后少了设备 {d['removed']}(不得删除 / 改动他台)")
    if create.get("device_name") != want_name:
        problems.append(f"新设备 device.plist name = {create.get('device_name')!r}, 应为 {want_name}"
                        + (f"({create.get('device_name_problem')})" if create.get("device_name_problem") else ""))
    origin = sorted(create.get("before", {}).get("udids") or [])
    if current is not None:
        cd = listing_diff(create.get("before") or {}, current)
        service += [f"运行中 {x}" for x in cd["service"]]
        if cd["added"] != ([udid] if is_udid(udid) else []) or cd["removed"]:
            problems.append(f"运行中 Devices 相对建前: 多出 {cd['added'] or '(无)'} / 少了 {cd['removed'] or '(无)'}; 应只多出本 run 这一台 {udid}")
    if require_deleted:
        delete = evidence.get("delete") if isinstance(evidence.get("delete"), dict) else None
        if delete is None:
            problems.append(f"本 run 专用模拟器 {udid} 未删除(证据无删除记录; 先在目标主机 sim-delete)")
        else:
            if delete.get("exit") != 0:
                problems.append(f"simctl delete 退出码 {delete.get('exit')!r}(≠ 0): {str(delete.get('stderr') or '').strip()[:300]}")
            dd = listing_diff(delete.get("before") or {}, delete.get("after") or {})
            service += [f"删台 {x}" for x in dd["service"]]
            if udid not in (delete.get("before") or {}).get("udids", []):
                problems.append(f"删台前清单无本 run 这一台 {udid}")
            if dd["removed"] != ([udid] if is_udid(udid) else []):
                problems.append(f"删台前后少了的设备 = {dd['removed'] or '(无)'}, 应只少本 run 这一台 {udid}(删错他台 / 未删除 = 拒)")
            if dd["added"]:
                problems.append(f"删台前后多出设备 {dd['added']}")
            final = sorted((delete.get("after") or {}).get("udids") or [])
            if final != origin:
                extra, gone = sorted(set(final) - set(origin)), sorted(set(origin) - set(final))
                problems.append(f"删台后清单 ≠ 建台前清单(其他设备有变: 多 {extra or '(无)'} / 少 {gone or '(无)'}); 若确认非本 run 所为, "
                                "由顾问在报告写明并撤销声明处理, 不放行收口")
    return {"ok": not problems, "problems": problems, "service": service, "udid": udid, "name": name}


def _simctl(*args: str) -> dict[str, Any]:
    """只调 `xcrun simctl create|delete`(调用方保证参数); 返回 {argv, exit, stdout, stderr}。工具缺 = exit None + 原因。"""
    argv = ["xcrun", "simctl", *args]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=SIMCTL_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"argv": argv, "exit": None, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}"}
    return {"argv": argv, "exit": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}


def _write_json_in_run(run_dir: str, rel: str, data: Any) -> str | None:
    """证据只写进本 run 目录(落点先经 judge_realpath); 返回问题原文或 None。"""
    path = posixpath.join(run_dir, rel)
    verdict = judge_realpath(run_dir, path)
    if not verdict["allowed"]:
        return f"[{verdict['code']}] 证据落点 {verdict['reason']}"
    os.makedirs(posixpath.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=1, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)
    return None


def _read_json(path: str) -> tuple[Any, str | None]:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle), None
    except FileNotFoundError:
        return None, f"{path} 不存在"
    except (OSError, ValueError) as exc:
        return None, f"{path} 读不出({exc})"


def _run_dir_problem(run_dir: str, rel: str) -> str | None:
    """sim-* / sys-snapshot 前置: run 目录规范、已由 init-run 建出、真实路径 = 字面, 证据落点在 run 目录内。"""
    verdict = judge_realpath(run_dir, posixpath.join(run_dir, rel))
    if not verdict["allowed"]:
        return f"[{verdict['code']}] {verdict['reason']}"
    if not os.path.isdir(run_dir):
        return f"[RUN_DIR_MISSING] run 目录 {run_dir} 不存在(先按开工稿运行 init-run 建目录链)"
    return None


def _sim_create_cli(args: argparse.Namespace) -> int:
    problem = _run_dir_problem(args.run_dir, SIM_EVIDENCE)
    if problem:
        print(f"DENY {problem}")
        return EXIT_DENY
    evidence_path = posixpath.join(args.run_dir, SIM_EVIDENCE)
    if os.path.lexists(evidence_path):
        print(f"DENY [SIM_ALREADY_CREATED] 本 run 已建过专用模拟器(证据 {evidence_path}); 一个 run 只建一台, 不重建 / 不覆盖证据")
        return EXIT_DENY
    for label, value in (("--device-type", args.device_type), ("--runtime", args.runtime)):
        if not value or value.startswith("-") or any(ch.isspace() for ch in value):
            print(f"DENY [SIM_ARGS_INVALID] {label} {value!r} 须为单个标识(xcrun simctl list devicetypes / runtimes 所列 id)")
            return EXIT_DENY
    name = sim_name(args.run_dir)
    ddir = devices_dir()
    before = devices_listing(ddir)
    result = _simctl("create", name, args.device_type, args.runtime)
    out_lines = [ln.strip() for ln in str(result["stdout"] or "").splitlines() if ln.strip()]
    udid = out_lines[-1] if result["exit"] == 0 and out_lines and is_udid(out_lines[-1]) else None
    after = devices_listing(ddir)
    device_name, name_problem = (None, "未取得 UDID")
    if udid is not None:
        device = posixpath.join(ddir, udid)
        if os.path.islink(device) or not os.path.isdir(device):
            name_problem = f"{device} 不是真实目录"
        else:
            device_name, name_problem = device_plist_name(device)
    evidence = {"schema": SIM_EVIDENCE_SCHEMA, "run_dir": args.run_dir, "name": name, "udid": udid, "device_type": args.device_type,
                "runtime": args.runtime, "devices_dir": ddir, "host": host_label(), "fingerprint": args.expect_fingerprint,
                "create": {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **result, "before": before, "after": after, "device_name": device_name,
                           "device_name_problem": name_problem},
                "delete": None, "verifies": []}
    problem = _write_json_in_run(args.run_dir, SIM_EVIDENCE, evidence)
    if problem:
        print(f"DENY {problem}")
        return EXIT_DENY
    verdict = verify_sim_evidence(evidence, run_dir=args.run_dir, require_deleted=False)
    d = listing_diff(before, after)
    print(f"devices {ddir}: 建前 {len(before['udids'])} 台 → 建后 {len(after['udids'])} 台; 多出 {d['added'] or '(无)'} 少了 {d['removed'] or '(无)'}")
    for line in verdict["service"]:
        print(f"service-side-effect {line}")
    if not verdict["ok"]:
        for line in verdict["problems"]:
            print(f"DENY [SIM_CREATE_UNVERIFIED] {line}")
        print(f"证据 {posixpath.join(args.run_dir, SIM_EVIDENCE)}(已建出的本 run 设备如有, 只能经 sim-delete 删除; 不碰他台)")
        return EXIT_DENY
    print(f"SIM_CREATED udid={udid} name={name} evidence={posixpath.join(args.run_dir, SIM_EVIDENCE)}")
    return EXIT_ALLOW


def _load_sim_evidence(run_dir: str) -> tuple[dict[str, Any] | None, str | None]:
    problem = _run_dir_problem(run_dir, SIM_EVIDENCE)
    if problem:
        return None, problem
    data, problem = _read_json(posixpath.join(run_dir, SIM_EVIDENCE))
    if problem:
        return None, f"[SIM_EVIDENCE_MISSING] {problem}(本 run 未经 sim-create 建台)"
    if not isinstance(data, dict) or data.get("schema") != SIM_EVIDENCE_SCHEMA:
        return None, f"[SIM_EVIDENCE_INVALID] 证据形不合(须为 {SIM_EVIDENCE_SCHEMA})"
    return data, None


def _sim_verify_cli(args: argparse.Namespace) -> int:
    evidence, problem = _load_sim_evidence(args.run_dir)
    if problem:
        print(f"DENY {problem}")
        return EXIT_DENY
    current = devices_listing(str(evidence.get("devices_dir") or devices_dir()))
    verdict = verify_sim_evidence(evidence, run_dir=args.run_dir, require_deleted=False, current=current)
    evidence.setdefault("verifies", []).append({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "current": current, "problems": verdict["problems"]})
    problem = _write_json_in_run(args.run_dir, SIM_EVIDENCE, evidence)
    if problem:
        print(f"DENY {problem}")
        return EXIT_DENY
    for line in verdict["service"]:
        print(f"service-side-effect {line}")
    if not verdict["ok"]:
        for line in verdict["problems"]:
            print(f"DENY [SIM_SET_CHANGED] {line}")
        return EXIT_DENY
    print(f"SIM_OK udid={evidence['udid']} 当前只多出本 run 这一台")
    return EXIT_ALLOW


def _sim_delete_cli(args: argparse.Namespace) -> int:
    evidence, problem = _load_sim_evidence(args.run_dir)
    if problem:
        print(f"DENY {problem}")
        return EXIT_DENY
    if evidence.get("delete") is not None:
        print(f"DENY [SIM_ALREADY_DELETED] 本 run 已执行过删除(证据 {posixpath.join(args.run_dir, SIM_EVIDENCE)}), 不重复删除")
        return EXIT_DENY
    pre = verify_sim_evidence(evidence, run_dir=args.run_dir, require_deleted=False)
    udid = evidence.get("udid")
    if not is_udid(udid) or evidence.get("name") != sim_name(args.run_dir):
        for line in pre["problems"] or ["证据无本 run UDID"]:
            print(f"DENY [SIM_NOT_OWN] {line}")
        return EXIT_DENY
    ddir = str(evidence.get("devices_dir") or devices_dir())
    device = posixpath.join(ddir, udid)
    if os.path.islink(device) or not os.path.isdir(device):
        print(f"DENY [SIM_NOT_OWN] {device} 不是真实目录(已不存在或被替换), 不删除")
        return EXIT_DENY
    device_name, name_problem = device_plist_name(device)
    if device_name != evidence["name"]:
        print(f"DENY [SIM_NOT_OWN] {device} 的 device.plist name = {device_name!r}{f'({name_problem})' if name_problem else ''}, "
              f"不是本 run 的 {evidence['name']}——不删除(防删错他台)")
        return EXIT_DENY
    before = devices_listing(ddir)
    result = _simctl("delete", udid)
    after = devices_listing(ddir)
    evidence["delete"] = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **result, "before": before, "after": after}
    problem = _write_json_in_run(args.run_dir, SIM_EVIDENCE, evidence)
    if problem:
        print(f"DENY {problem}")
        return EXIT_DENY
    verdict = verify_sim_evidence(evidence, run_dir=args.run_dir, require_deleted=True)
    d = listing_diff(before, after)
    print(f"devices {ddir}: 删前 {len(before['udids'])} 台 → 删后 {len(after['udids'])} 台; 少了 {d['removed'] or '(无)'} 多出 {d['added'] or '(无)'}")
    for line in verdict["service"]:
        print(f"service-side-effect {line}")
    if not verdict["ok"]:
        for line in verdict["problems"]:
            print(f"DENY [SIM_DELETE_UNVERIFIED] {line}")
        return EXIT_DENY
    print(f"SIM_DELETED udid={udid} name={evidence['name']} 前后比对: 只多出并只删除这一台 evidence={posixpath.join(args.run_dir, SIM_EVIDENCE)}")
    return EXIT_ALLOW


def darwin_user_temp_dir() -> str:
    """Darwin 用户临时目录(`getconf DARWIN_USER_TEMP_DIR`; 不读 TMPDIR——TMPDIR 已被重定向到 run 内)。读不出 = HostIdentityError 同类拒。"""
    try:
        proc = subprocess.run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HostIdentityError(f"getconf DARWIN_USER_TEMP_DIR 失败: {exc}") from exc
    value = (proc.stdout or "").strip().rstrip("/")
    if proc.returncode != 0 or not value.startswith("/"):
        raise HostIdentityError(f"getconf DARWIN_USER_TEMP_DIR 无可用输出(退出码 {proc.returncode})")
    return value


def temp_listing(temp_dir: str, patterns: list[str]) -> dict[str, list[Any]]:
    """系统临时目录顶层与 patterns 匹配的项 {名: [类型, 大小, mtime 整秒]}(只读, 不进入, 不跟随链接)。"""
    out: dict[str, list[Any]] = {}
    if not os.path.isdir(temp_dir):
        return out
    for name in sorted(os.listdir(temp_dir)):
        if any(fnmatch.fnmatchcase(name, p) for p in patterns):
            full = os.path.join(temp_dir, name)
            st = os.lstat(full)
            kind = "link" if os.path.islink(full) else "dir" if os.path.isdir(full) else "file"
            out[name] = [kind, int(st.st_size), int(st.st_mtime)]
    return out


def _sys_snapshot_cli(args: argparse.Namespace) -> int:
    problem = _run_dir_problem(args.run_dir, SIDE_EVIDENCE)
    if problem:
        print(f"DENY {problem}")
        return EXIT_DENY
    patterns = [p for p in (args.pattern or []) if p]
    if not patterns or any("/" in p for p in patterns):
        print("DENY [SIDE_PATTERN_INVALID] --pattern 须至少一个且为顶层名 glob(取自开工稿, 声明 ios_simulator.xcode_temp_side_effects)")
        return EXIT_DENY
    try:
        temp_dir = args.temp_dir.rstrip("/") if args.temp_dir else darwin_user_temp_dir()
    except HostIdentityError as exc:
        print(f"ERROR [TEMP_DIR_UNREADABLE] {exc}(非 macOS 或 getconf 不可用; 显式 --temp-dir 给出系统临时目录)", file=sys.stderr)
        return EXIT_ERROR
    if canonical_problem(temp_dir):
        print(f"DENY [PATH_NOT_CANONICAL] --temp-dir {canonical_problem(temp_dir)}")
        return EXIT_DENY
    path = posixpath.join(args.run_dir, SIDE_EVIDENCE)
    data, read_problem = _read_json(path)
    if args.phase == "before":
        if data is not None:
            print(f"DENY [SIDE_BEFORE_EXISTS] 本 run 已有前快照 {path}(一个 run 只取一次前快照, 不覆盖)")
            return EXIT_DENY
        data = {"schema": SIDE_EVIDENCE_SCHEMA, "run_dir": args.run_dir, "temp_dir": temp_dir, "patterns": patterns,
                "before_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "before": temp_listing(temp_dir, patterns), "after": None, "added": [], "removed": [], "changed": []}
        problem = _write_json_in_run(args.run_dir, SIDE_EVIDENCE, data)
        if problem:
            print(f"DENY {problem}")
            return EXIT_DENY
        print(f"SIDE_BEFORE {len(data['before'])} 项 temp_dir={temp_dir} patterns={patterns} evidence={path}")
        return EXIT_ALLOW
    if data is None or not isinstance(data, dict) or data.get("schema") != SIDE_EVIDENCE_SCHEMA:
        print(f"DENY [SIDE_BEFORE_MISSING] 无前快照({read_problem or '证据形不合'}); 先 --phase before")
        return EXIT_DENY
    if data.get("temp_dir") != temp_dir or data.get("patterns") != patterns:
        print(f"DENY [SIDE_SCOPE_MISMATCH] 后快照的 temp_dir / patterns 须与前快照一致({data.get('temp_dir')} {data.get('patterns')})")
        return EXIT_DENY
    after = temp_listing(temp_dir, patterns)
    before = data.get("before") or {}
    data.update({"after_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "after": after, "added": sorted(set(after) - set(before)), "removed": sorted(set(before) - set(after)),
                 "changed": sorted(n for n in set(after) & set(before) if after[n] != before[n])})
    problem = _write_json_in_run(args.run_dir, SIDE_EVIDENCE, data)
    if problem:
        print(f"DENY {problem}")
        return EXIT_DENY
    for key, mark in (("added", "+"), ("removed", "-"), ("changed", "~")):
        for name in data[key]:
            print(f"SIDE_EFFECT {mark} {posixpath.join(temp_dir, name)}")
    total = len(data["added"]) + len(data["removed"]) + len(data["changed"])
    print(f"SIDE_EFFECTS {total} 处(Xcode 自写系统临时目录 = 系统副作用: 已记入 {path}, 未删除, 不是 run 产物)")
    return EXIT_ALLOW


def judge_sim_target(run_dir: str, udid: str, target: str, home: str | None = None) -> dict[str, Any]:
    """主机侧本 run 专用模拟器设备目录判定: 目标真实路径须在 <Devices>/<udid> 内, 设备目录真实 = 字面, device.plist name = 本 run 名。"""
    if not is_udid(udid):
        return {"allowed": False, "code": "SIM_NOT_BOUND", "reason": f"--sim-udid {udid!r} 不是 UDID", "real_target": None, "real_run_dir": None}
    device = posixpath.join(devices_dir(home), udid)
    verdict = judge_realpath(device, target)
    if not verdict["allowed"]:
        return verdict
    try:
        want = sim_name(run_dir)
    except ValueError as exc:
        return {"allowed": False, "code": "PATH_NOT_CANONICAL", "reason": str(exc), "real_target": None, "real_run_dir": None}
    name, problem = device_plist_name(device)
    if name != want:
        return {"allowed": False, "code": "SIM_NOT_OWN_RUN", "reason": f"设备 {udid} 的 device.plist name = {name!r}"
                f"{f'({problem})' if problem else ''}, 不是本 run 的 {want}", "real_target": verdict["real_target"], "real_run_dir": None}
    return {**verdict, "reason": f"目标真实路径 {verdict['real_target']} 在本 run 专用模拟器 {want}({udid})设备目录内"}


# ---------------------------------------------------------------------------
# CLI(目标主机上运行)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# AIPOS-F331 件④–⑦: 临时目录的列举 / 复核 / 删除(归属与引用判定在治理根侧 scratch_lifecycle; 本机直接 import, 跨机按摘要送入)
# ---------------------------------------------------------------------------

SCRATCH_MARKER = ".lybra-scratch.json"
SCRATCH_MARKER_KIND = "lybra-scratch-v1"
_SCRATCH_TICK = 256
_RECHECK_SECONDS = 600.0
_AHEAD_PROBE, _CACHED_STEP = 256, 1e-5  # 前 256 项平均每项不到 10 微秒 = 没有碰到磁盘


class ScratchTimeUp(Exception):
    """到时限(整份结果不完整)。"""


class ScratchChanged(Exception):
    """复核时内容与预期不符。"""


class ScratchSkip(Exception):
    """这一项不动: reason = 原因码, detail = 补充。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason, self.detail = reason, detail


def scratch_key(root: str, rel: str) -> str:
    """一个条目的短键(预演摘要里认条目用; 不含内容)。"""
    return hashlib.sha256(f"{root}\0{rel}".encode("utf-8", "surrogateescape")).hexdigest()[:12]


def path_norm(text: str, case_insensitive: bool) -> str:
    """路径比较用的归一形: Unicode 组合形统一; 大小写不敏感的文件系统再折叠大小写。"""
    out = unicodedata.normalize("NFC", text)
    return out.casefold() if case_insensitive else out


_NAME_CHAR = re.compile(r"[A-Za-z0-9_-]")
_LINKS_KEPT = 5000


def paths_touch(one: str, other: str) -> bool:
    """两个条目内路径是否互相包含("" = 整个条目)。文字与命令行里的路径遇空格就断, 所以断在名字边界上的前半段也算。"""
    short, long = sorted((one, other), key=len)
    return long.startswith(short) and (not short or len(short) == len(long) or not _NAME_CHAR.match(long[len(short):]))


def _is_case_insensitive() -> bool:
    return platform.system() == "Darwin"


def _open_dir(name: str, dir_fd: int | None = None) -> int:
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)


def open_dir_chain(path: str, start_fd: int | None = None) -> int:
    """从 / (或 start_fd)起逐级 O_NOFOLLOW 打开目录: 任何一级是符号链接 = 打不开。返回末级目录描述符(调用方关闭)。"""
    fd = _open_dir("/") if start_fd is None else os.dup(start_fd)
    try:
        for part in [p for p in path.split("/") if p]:
            if part in (".", ".."):
                raise OSError(errno.EINVAL, "path component not allowed", path)
            inner = _open_dir(part, dir_fd=fd)
            os.close(fd)
            fd = inner
        return fd
    except BaseException:
        os.close(fd)
        raise


def write_scratch_marker(directory: str, fields: dict[str, Any]) -> bool:
    """在一个目录里写归属标记(只供辨认, 不赋予删除资格)。标记记下该目录自己的设备号与 inode: 整份复制到别处即对不上。
    已有标记 = 不动, 返回 False。失败 = OSError。"""
    fd = _open_dir(directory)
    try:
        st = os.fstat(fd)
        body = {"kind": SCRATCH_MARKER_KIND, **fields, "dir_dev": st.st_dev, "dir_ino": st.st_ino}
        try:
            out = os.open(SCRATCH_MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        except FileExistsError:
            return False
        with os.fdopen(out, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(body, ensure_ascii=False, sort_keys=True) + "\n")
        return True
    finally:
        os.close(fd)


def _read_scratch_marker(fd: int, st: os.stat_result) -> dict[str, Any] | None:
    """条目根上的归属标记 {fields, bound}; 无 = None。读不出 / 形不合 = {fields: {}, bound: False}(不当有效)。"""
    try:
        handle_fd = os.open(SCRATCH_MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError:
        return {"fields": {}, "bound": False}
    with os.fdopen(handle_fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return {"fields": {}, "bound": False}
        raw = handle.read(65536)
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        data = None
    if not isinstance(data, dict) or data.get("kind") != SCRATCH_MARKER_KIND:
        return {"fields": {}, "bound": False}
    return {"fields": {k: v for k, v in data.items() if isinstance(v, (str, int))},
            "bound": (data.get("dir_dev"), data.get("dir_ino")) == (st.st_dev, st.st_ino)}


#: 按内容分的类(AIPOS-F340; 声明 config.schema scratch.content): 前两类可再生, 其余一律保留
REGENERABLE = ("cache", "intermediate")
PROTECTED = ("signing", "installer", "evidence", "source")
CONTENT_CLASSES = (*REGENERABLE, *PROTECTED, "other")
HELD = ("signing", "installer", "evidence")  # 到期草稿也留下的三类(AIPOS-F342)


def _path_glob(glob: str) -> str:
    """声明里的路径写法 → 正则片段: * 不跨目录, 「**/」任意层目录, 结尾 ** 其下全部, ? 一个字符, [..] 字符集, <hash> 工具生成的目录名。"""
    out = []
    for token in re.findall(r"<hash>|\*\*/|\*\*|\*|\?|\[[^\]/]+\]|.", glob, re.S):
        out.append({"<hash>": "[0-9a-z]{20,64}", "**/": "(?:[^/]+/)*", "**": ".+", "*": "[^/]*", "?": "[^/]"}.get(token)
                   or (token if len(token) > 1 else re.escape(token)))
    return "".join(out)


def _any_glob(globs: list[str]) -> Any:
    return re.compile("|".join(f"(?:{_path_glob(g)})" for g in globs) or r"(?!)")


def content_rule_problem(rule: Any) -> str | None:
    """一条缓存认法的形状问题(None = 可用)。只凭目录名、没有标志文件的不收。"""
    if not isinstance(rule, dict) or set(rule) - {"id", "kind", "names", "beside", "inside", "holds", "links", "code", "label", "listed_in"}:
        return "keys"
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", str(rule.get("id") or "")):
        return "id"
    if rule.get("kind") not in REGENERABLE:
        return "kind"
    for key in ("names", "beside", "inside", "holds"):
        globs = rule.get(key, [] if key == "beside" else None)
        if not isinstance(globs, list) or (key != "beside" and not globs):
            return key
        for glob in globs:
            parts = glob.split("/") if isinstance(glob, str) else [""]
            if any(p in ("", ".", "..") or re.search(r"[\x00-\x1f]", p) for p in parts) or (key in ("names", "beside") and len(parts) > 1):
                return key
            if re.search(r"\[[!^]", glob):
                return key  # 反向字符集会跨过目录边界
            if key in ("beside", "inside") and ("**" in glob or set(glob) <= set("*?/")):
                return key  # 标志须写得出名字
            try:
                re.compile(_path_glob(glob))
            except re.error:
                return key
    if any(not isinstance(rule.get(k, False), bool) for k in ("links", "code")):
        return "links / code"
    return None if rule.get("listed_in") is None or rule["listed_in"] in rule["inside"] else "listed_in"


def pair_rule_problem(rule: Any, spec: dict[str, Any]) -> str | None:
    """一条重复包声明 {id, label, copy: 构建位置, keep: 保留位置} 的形状问题(None = 可用; AIPOS-F346)。两个位置都从同一个构建目录写起, 层数固定,
    末段写明后缀; 后缀属于保留物名字(安装包、签名材料、日志、源码)或 spec.copy_never 的不收。"""
    if not isinstance(rule, dict) or set(rule) != {"id", "label", "copy", "keep"}:
        return "keys"
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", str(rule["id"] or "")):
        return "id"
    if not isinstance(rule["label"], str) or not rule["label"].strip() or "\n" in rule["label"]:
        return "label"
    never = _any_glob([g.casefold() for g in spec["copy_never"]])
    rules = ContentRules({**spec, "caches": [], "pairs": []})
    for key in ("copy", "keep"):
        parts = rule[key].split("/") if isinstance(rule[key], str) else [""]
        tail = re.search(r"\.[A-Za-z0-9]+$", parts[-1])
        if any(p in ("", ".", "..") or "**" in p or "<" in p or re.search(r"\[[!^]|[\x00-\x1f]", p) for p in parts) or not tail:
            return key
        if key == "copy" and (never.fullmatch(f"x{tail.group(0)}".casefold()) or rules.named(f"x{tail.group(0)}")):
            return key
        try:
            re.compile(_path_glob(rule[key]))
        except re.error:
            return key
    return "copy = keep" if rule["copy"] == rule["keep"] else None


class PairRules:
    """项目声明的成对位置(AIPOS-F346): 一个文件在哪个构建目录里、是构建副本还是保留副本。只看路径。"""

    def __init__(self, rules: list[dict[str, Any]]) -> None:
        self.sides = [(index, role, rule[role].count("/") + 1, re.compile(_path_glob(rule[role]))) for index, rule in enumerate(rules) for role in ("copy", "keep")]
        self.tails = tuple({rule[role][rule[role].rindex("."):] for rule in rules for role in ("copy", "keep")})

    def roles(self, rel: str) -> list[tuple[int, str, str]]:
        """[(第几条声明, copy | keep, 构建目录)]。"""
        parts = rel.split("/")
        return [(index, role, "/".join(parts[:-depth])) for index, role, depth, pattern in self.sides
                if len(parts) >= depth and pattern.fullmatch("/".join(parts[-depth:]))]


class ContentRules:
    """config.schema scratch.content(加上项目补充的缓存认法)的解释器: 只看名字、位置、类型。"""

    def __init__(self, spec: dict[str, Any]) -> None:
        # 名字的四种写法: 名字 / 名字* / *后缀 / *包含*(逐个文件都要认, 用字符串比较, 比正则快几倍)
        self.kept = [(kind, frozenset(g for g in globs if "*" not in g), tuple(g[:-1] for g in globs if g.count("*") == 1 and g[-1] == "*"),
                      tuple(g[1:] for g in globs if g.count("*") == 1 and g[0] == "*"), [g[1:-1] for g in globs if g.count("*") == 2])
                     for kind, globs in ((k, [g.casefold() for g in (*spec["protected"][k], *([spec["evidence_dir"]] if k == "evidence" else []))]) for k in PROTECTED)]
        self.pairs = PairRules(spec.get("pairs") or [])
        self.known: dict[str, str | None] = {}
        self.caches = [{**r, "names_re": _any_glob(r["names"]), "holds_re": _any_glob(r["holds"]), "beside_re": [_any_glob([g]) for g in r.get("beside") or []],
                        "inside_plain": frozenset(g.split("/")[0] for g in r["inside"] if not re.search(r"[*?\[<]", g.split("/")[0])),
                        "inside_re": [[_any_glob([p]) for p in g.split("/")] for g in r["inside"]]} for r in spec["caches"]]

    def named(self, name: str) -> str | None:
        """名字(文件或目录)属于哪一类保留物。"""
        if name not in self.known:
            if len(self.known) >= 100_000:
                self.known.clear()
            low = path_norm(name, True)
            self.known[name] = next((kind for kind, exact, head, tail, inner in self.kept
                                     if low in exact or low.startswith(head) or low.endswith(tail) or any(part in low for part in inner)), None)
        return self.known[name]

    def cache_at(self, fd: int, name: str, names: frozenset[str], around: Any) -> tuple[dict[str, Any], set[str]] | None:
        """这个目录是不是一块可再生缓存: (认出它的规则, 标志文件的相对路径)。标志一个都不能少, 且不认符号链接。"""
        for rule in self.caches:
            if not rule["inside_plain"] <= names or not rule["names_re"].fullmatch(name):
                continue
            if not all(any(p.fullmatch(n) for n in around) for p in rule["beside_re"]):
                continue
            marks = [_find_marker(fd, names, parts) for parts in rule["inside_re"]]
            if all(marks):
                return rule, set(marks)
        return None


def _find_marker(fd: int, names: Any, parts: list[Any]) -> str | None:
    for name in names:
        if not parts[0].fullmatch(name):
            continue
        mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
        if len(parts) == 1:
            if stat.S_ISREG(mode) or stat.S_ISDIR(mode):
                return name
        elif stat.S_ISDIR(mode):
            inner = _open_dir(name, dir_fd=fd)
            try:
                deeper = _find_marker(inner, sorted(os.listdir(inner)), parts[1:])
            finally:
                os.close(inner)
            if deeper:
                return f"{name}/{deeper}"
    return None


class _Place:
    """遍历到一处时的内容上下文: forced = 其下整个算哪一类保留物, cache = 正在哪块缓存里, repo = 所在 git 仓, sealed = 其下不再认缓存。"""

    __slots__ = ("forced", "cache", "repo", "sealed", "around")

    def __init__(self, forced: str | None = None, cache: dict[str, Any] | None = None, repo: str | None = None, sealed: bool = False,
                 around: Any = ()) -> None:
        self.forced, self.cache, self.repo, self.sealed, self.around = forced, cache, repo, sealed, around


class _ScratchWalk:
    """一个条目的只读遍历(全程基于目录描述符, 不跟符号链接): 内容指纹 / 大小 / 文件数 / 最近修改 / 保护线索。
    给了 rules(ContentRules)= 顺带按内容分类: content 各类占用与文件数, caches 找到的可再生缓存。"""

    def __init__(self, deadline: float, keep_tree: bool = False, rules: ContentRules | None = None, tolerant: bool = False, wanted: list[str] | None = None) -> None:
        self.deadline, self.keep_tree, self.rules, self.tolerant = deadline, keep_tree, rules, tolerant
        self.wanted = wanted  # AIPOS-F350: 发布目录里要认的包名; packages = 名字对得上的文件, pointers = 全部符号链接
        self.packages: list[dict[str, Any]] = []
        self.pointers: list[str] = []
        self.tails = rules.pairs.tails if rules is not None else ()
        self.picks: list[dict[str, Any]] = []
        self.links: list[str] | None = []  # 里面的符号链接(None = 太多, 没记全)
        self.trouble: dict[str, str] = {}  # 看不全的子目录 → 原因(tolerant = 记下并继续看别处; 整个条目仍算读不出)
        self.uid = os.getuid()
        self.hash = hashlib.sha256()
        self.size = self.files = self.mtime = self.ticks = 0
        self.seen: set[tuple[int, int]] = set()
        self.git: list[str] = []
        self.foreign = self.mount = self.device = False
        self.sizes: dict[str, int] = {}
        self.content: dict[str, list[int]] = {}
        self.caches: list[dict[str, Any]] = []
        self.lines: list[str] = []

    def _tick(self, count: int) -> None:
        self.ticks += count
        if self.ticks >= _SCRATCH_TICK:
            self.ticks = 0
            if time.monotonic() > self.deadline:
                raise ScratchTimeUp()

    def _node(self, st: os.stat_result, rel: str, link: str = "", place: _Place | None = None, name: str = "") -> dict[str, Any] | None:
        """记一项: 指纹、大小、保护线索、分类。节点只在要保留整棵树时才建。"""
        mode = st.st_mode
        folder = stat.S_ISDIR(mode)
        kind, size, blocks = stat.S_IFMT(mode), 0 if folder else st.st_size, getattr(st, "st_blocks", 0) * 512
        ident = (st.st_dev, st.st_ino)
        self.lines.append(f"{rel}\0{kind}\0{ident[0]}\0{ident[1]}\0{size}\0{st.st_mtime_ns}\0{link}\n")
        first = st.st_nlink == 1 or ident not in self.seen
        if first:
            if st.st_nlink > 1 and not folder:
                self.seen.add(ident)
            self.size += blocks
        if st.st_mtime_ns > self.mtime:
            self.mtime = st.st_mtime_ns
        if st.st_uid != self.uid:
            self.foreign = True
        marks: dict[str, Any] = {}
        if not folder:
            self.files += 1
            if stat.S_ISBLK(mode) or stat.S_ISCHR(mode):
                self.device = True
            if place is not None and rel != SCRATCH_MARKER:
                marks = self._classify(st, rel, name, place, blocks if first else 0)
        if not self.keep_tree:
            return None
        if not folder:
            self.sizes[rel] = blocks
        return {"kind": kind, "dev": ident[0], "ino": ident[1], "size": size, "mtime_ns": st.st_mtime_ns, "children": None, **marks}

    def _classify(self, st: os.stat_result, rel: str, name: str, place: _Place, blocks: int) -> dict[str, Any]:
        """一个文件归哪类: {class, fits: 是所在缓存自己会生成的文件, drop: 可再生(fits 且名字不像保留物)}。"""
        cache, named = place.cache, self.rules.named(name)
        drop = fits = False
        if cache is not None:
            rule = cache["rule"]
            fits = (place.forced is None and (stat.S_ISREG(st.st_mode) or (stat.S_ISLNK(st.st_mode) and bool(rule.get("links"))))
                    and rule["holds_re"].fullmatch(rel[len(cache["rel"]) + 1:]) is not None)
            drop = fits and (named is None or (named == "source" and bool(rule.get("code"))))
            slot = cache["drop" if drop else "kept"]
            slot[0] += 1
            slot[1] += blocks if st.st_nlink == 1 else 0  # 别处还有硬链接的, 删了也不腾空间
        kind = cache["rule"]["kind"] if drop else (named if named not in (None, "source") else place.forced or named or "other")
        total = self.content.setdefault(kind, [0, 0])
        total[0] += 1
        total[1] += blocks
        return {"class": kind, "fits": fits, "drop": drop, "unknown": named is None and not drop and stat.S_ISREG(st.st_mode)}

    def _enter(self, fd: int, name: str, rel: str, names: frozenset[str], place: _Place) -> _Place:
        """走进一个目录: 它是保留物(整个算那一类, 其下不再认缓存)、git 仓、还是一块缓存。"""
        repo = rel if self.git and self.git[-1] == rel else place.repo
        named = self.rules.named(name) if rel else None
        if place.cache is not None:
            code = named == "source" and place.cache["rule"].get("code")
            forced = place.forced or ("source" if repo != place.repo else None if code else named)
            return _Place(forced, place.cache, repo, True)
        forced = place.forced if place.forced in HELD else named or place.forced or ("source" if repo is not None else None)
        sealed = place.sealed or named not in (None, "source")
        if not sealed and rel and repo != rel:
            found = self.rules.cache_at(fd, name, names, place.around)
            if found:
                cache = {"rel": rel, "rule": found[0], "marks": found[1], "repo": repo, "drop": [0, 0], "kept": [0, 0], "hash": hashlib.sha256(), "foreign": False, "mount": False}
                self.caches.append(cache)
                return _Place(None, cache, repo, True)
        return _Place(forced, None, repo, sealed, names)

    def walk(self, parent_fd: int, name: str, dev: int, rel: str = "") -> dict[str, Any] | None:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        place = _Place() if self.rules is not None else None
        if st.st_dev == dev and stat.S_ISDIR(st.st_mode):
            return self._folder(parent_fd, name, dev, rel, place, st)
        self.mount = self.mount or st.st_dev != dev
        return self._node(st, rel, os.readlink(name, dir_fd=parent_fd) if stat.S_ISLNK(st.st_mode) else "", place, name)

    def _folder(self, parent_fd: int, name: str, dev: int, rel: str, place: _Place | None, st: os.stat_result) -> dict[str, Any] | None:
        """一个目录: 里面按 inode 号(盘上顺序)逐项看, 先看文件再往下走——按名字顺序会让机械盘来回寻道。"""
        fd = _open_dir(name, dir_fd=parent_fd)
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
                raise ScratchChanged(rel)
            node = self._node(opened, rel)
            with os.scandir(fd) as entries:
                names = [child for _ino, child in sorted((e.inode(), e.name) for e in entries)]
            self._tick(len(names) + 1)
            known = frozenset(names)
            if ".git" in known or {"HEAD", "objects", "refs"} <= known:
                self.git.append(rel)
            inner = self._enter(fd, name, rel, known, place) if place is not None else None
            if node is not None and inner is not None:
                node["class"] = inner.forced
            prefix = f"{rel}/" if rel else ""
            children: dict[str, Any] = {}
            folders: list[tuple[str, os.stat_result]] = []
            cache = inner.cache if inner is not None and inner.cache is not None and "hash" in inner.cache else None
            for child in names:
                seen = os.stat(child, dir_fd=fd, follow_symlinks=False)
                if cache is not None:
                    cache["foreign"] = cache["foreign"] or seen.st_uid != self.uid
                    cache["mount"] = cache["mount"] or seen.st_dev != dev
                if stat.S_ISDIR(seen.st_mode) and seen.st_dev == dev:
                    folders.append((child, seen))
                    continue
                self.mount = self.mount or seen.st_dev != dev
                children[child] = self._node(seen, prefix + child, os.readlink(child, dir_fd=fd) if stat.S_ISLNK(seen.st_mode) else "", inner, child)
                if stat.S_ISLNK(seen.st_mode) and self.links is not None:
                    self.links.append(prefix + child)
                    if len(self.links) > _LINKS_KEPT:
                        self.links = None
                if child.endswith(self.tails):
                    self._pick(prefix + child, seen, inner, dev)
                if self.wanted is not None:
                    self._release_file(prefix + child, child, seen)
            told = "".join(self.lines).encode("utf-8", "surrogateescape")
            self.hash.update(told)
            if cache is not None:  # 这一块缓存自己的指纹: 别处的变化不影响它
                cache["hash"].update(told)
            self.lines.clear()
            for child, seen in folders:
                children[child] = self._deeper(fd, child, dev, prefix + child, inner, seen)
            if node is not None:
                node["children"] = children
            return node
        finally:
            os.close(fd)

    def _deeper(self, fd: int, child: str, dev: int, rel: str, inner: _Place | None, seen: os.stat_result) -> dict[str, Any] | None:
        try:
            return self._folder(fd, child, dev, rel, inner, seen)
        except (OSError, ScratchChanged) as exc:
            if not self.tolerant or not isinstance(exc, ScratchChanged) and exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES, errno.EPERM):
                raise
            self.lines.clear()  # 只剩那个目录没写完的部分
            self.trouble[rel] = f"{type(exc).__name__}: {rel}"
            return None

    def _pick(self, rel: str, st: os.stat_result, place: _Place | None, dev: int) -> None:
        """落在项目声明的成对位置上的文件(AIPOS-F346): 记下比对与复核要用的事实。kept = 路径里有保留物名字(哪一类)。"""
        for index, role, home in self.rules.pairs.roles(rel):
            self.picks.append({"rel": rel, "pair": index, "role": role, "home": home, "ident": file_ident(st), "blocks": getattr(st, "st_blocks", 0) * 512,
                               "links": st.st_nlink, "regular": stat.S_ISREG(st.st_mode) and st.st_dev == dev, "mine": st.st_uid == self.uid,
                               "repo": place.repo if place else None, "kept": next((k for part in rel.split("/") if (k := self.rules.named(part))), None)})

    def _release_file(self, rel: str, name: str, st: os.stat_result) -> None:
        """AIPOS-F350: 发布目录里的一个文件: 服务包(名字正好对上 = exact; 只是包含包名的多半是旧包备份)或符号链接。"""
        if stat.S_ISLNK(st.st_mode):
            self.pointers.append(rel)
        elif stat.S_ISREG(st.st_mode) and (hit := [p for p in self.wanted if fnmatch.fnmatchcase(name, f"*{p}*")]):
            self.packages.append({"rel": rel, "ident": file_ident(st), "blocks": getattr(st, "st_blocks", 0) * 512, "links": st.st_nlink, "mine": st.st_uid == self.uid,
                                  "patterns": hit, "exact": [p for p in hit if fnmatch.fnmatchcase(name, p)], "kept": self.rules.named(name) if self.rules else None})

    def fingerprint(self) -> str:
        if self.lines:
            self.hash.update("".join(self.lines).encode("utf-8", "surrogateescape"))
            self.lines.clear()
        return self.hash.hexdigest()

    def cache_rows(self) -> list[dict[str, Any]]:
        """找到的可再生缓存: 位置、认出它的规则、可清的文件数与占用、其中要留下的文件数、所在 git 仓。"""
        return [{"rel": c["rel"], "rule": c["rule"]["id"], "kind": c["rule"]["kind"], "files": c["drop"][0], "size": c["drop"][1], "kept": c["kept"][0],
                 "repo": c["repo"], "fp": c["hash"].hexdigest(), "foreign": c["foreign"], "mount": c["mount"]} for c in sorted(self.caches, key=lambda c: c["rel"]) if c["drop"][0]]


def file_ident(st: os.stat_result) -> list[int]:
    """认一个普通文件还是不是刚才那一个、有没有被写过。"""
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _mount_points() -> list[str]:
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as handle:
            rows = [line.split(" ") for line in handle]
    except FileNotFoundError:
        return []  # 非 Linux: 挂载点由设备号不同识别(_ScratchWalk.mount)
    return [re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), row[4]) for row in rows if len(row) > 4]


def _ancestor_pids() -> set[int]:
    pids, pid = {os.getpid()}, os.getppid()
    while pid > 1 and pid not in pids:
        pids.add(pid)
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as handle:
                pid = int(handle.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return pids


def process_paths(prefixes: list[str], deadline: float | None = None, unseen: list[tuple[int, str]] | None = None) -> list[tuple[int, str, bool]] | None:
    """正在使用这些前缀下路径的进程 [(pid, 路径或命令行, 是否命令行)]: 工作目录 / 根 / 可执行文件 / 已打开文件 / 命令行参数。
    看不到进程表 / 到 deadline 仍没看完 = None(调用方按「判不出」处理, 不删)。他人进程的打开文件本用户无权读, 只看其命令行。
    给了 unseen(AIPOS-F350, 发布目录)= 另看环境变量与内存映射, 并把看不全的他人进程 (pid, 命令行) 记进去(只在 Linux)。"""
    found: list[tuple[int, str, bool]] = []

    def add(pid: int, text: str, cmdline: bool) -> None:
        if any(p in text for p in prefixes):
            found.append((pid, text, cmdline))

    def left(limit: float) -> float:
        return limit if deadline is None else max(0.1, min(limit, deadline - time.monotonic()))

    if not os.path.isdir("/proc/self"):
        try:
            files = subprocess.run(["lsof", "-nP", "-w", "-u", str(os.getuid()), "-Fpn"], capture_output=True, text=True,
                                   errors="surrogateescape", timeout=left(60))
            table = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, errors="surrogateescape",
                                   timeout=left(30))
        except (OSError, subprocess.SubprocessError):
            return None
        if table.returncode != 0 or not files.stdout:
            return None
        me = _ancestor_pids()
        pid = 0
        for line in files.stdout.splitlines():
            if line.startswith("p"):
                pid = int(line[1:])
            elif line.startswith("n") and pid != os.getpid():
                add(pid, line[1:], False)
        for line in table.stdout.splitlines():
            head, _, command = line.strip().partition(" ")
            if head.isdigit() and int(head) not in me:
                add(int(head), command, True)
        return found
    me = _ancestor_pids()
    try:
        pids = [int(n) for n in os.listdir("/proc") if n.isdigit()]
    except OSError:
        return None
    for pid in pids:
        if pid == os.getpid():
            continue
        if deadline is not None and time.monotonic() > deadline:
            return None
        base = f"/proc/{pid}"
        links = [f"{base}/{n}" for n in ("cwd", "root", "exe")]
        hidden = False
        try:
            links += [f"{base}/fd/{n}" for n in os.listdir(f"{base}/fd")]
        except OSError as exc:
            hidden = isinstance(exc, PermissionError)  # 他人进程 / 刚退出: 只剩命令行可看
        if unseen is not None and not hidden and pid not in me:
            for text in _deep_texts(base):
                add(pid, text, True)
        for link in links:
            try:
                add(pid, os.readlink(link), False)
            except OSError:
                continue
        if pid not in me:
            try:
                with open(f"{base}/cmdline", "rb") as handle:
                    command = handle.read().replace(b"\0", b" ").decode("utf-8", "surrogateescape")
            except OSError:
                continue
            add(pid, command, True)
            if hidden and unseen is not None and command:  # 没有命令行的是内核线程
                unseen.append((pid, command))
    return found


def _deep_texts(base: str) -> list[str]:
    """一个进程的环境变量值(当前目录类的不算: 那是启动它的终端带进来的)与映射着的文件。读不到 = 没有。"""
    texts: list[str] = []
    try:
        with open(f"{base}/environ", "rb") as handle:
            texts += [value for name, sep, value in (e.decode("utf-8", "surrogateescape").partition("=") for e in handle.read().split(b"\0")) if sep and name not in ("PWD", "OLDPWD", "_")]
        with open(f"{base}/maps", encoding="utf-8", errors="surrogateescape") as lines:
            texts += {parts[5].rstrip("\n") for line in lines if len(parts := line.split(None, 5)) == 6 and parts[5].startswith("/")}
    except OSError:
        return texts
    return texts


def path_in_use(processes: list[tuple[int, str, bool]], forms: list[str], case_insensitive: bool) -> list[int]:
    """用到 forms(同一目录的各种写法)任一的进程号。"""
    hits: set[int] = set()
    for pid, text, cmdline in processes:
        hay = path_norm(text, case_insensitive)
        for form in forms:
            needle = path_norm(form, case_insensitive)
            if cmdline:
                if re.search(re.escape(needle) + r"(?![A-Za-z0-9._-])", hay):
                    hits.add(pid)
            elif hay == needle or hay.startswith(needle + "/") or hay.startswith(needle + " (deleted)"):
                hits.add(pid)
    return sorted(hits)


def used_inside(processes: list[tuple[int, str, bool]], forms: list[str], case_insensitive: bool) -> list[list[Any]]:
    """AIPOS-F346: 这些进程用着目录(forms = 它的各种写法)里的哪些部分: [[进程号, 条目内相对路径]]("" = 目录本身, 或说不清是哪一部分)。判法与 path_in_use 相同。"""
    found: set[tuple[int, str]] = set()
    for pid, text, cmdline in processes:
        hay = path_norm(text, case_insensitive)
        for form in forms:
            needle = path_norm(form, case_insensitive)
            if cmdline:
                tails = [hay[m.end():] for m in re.finditer(re.escape(needle) + r"(?![A-Za-z0-9._-])", hay)]
                tails = [re.match(r"[^\s\"'`;|&<>()=,:]*", t).group(0) if t.startswith("/") else "" for t in tails]
            else:
                tails = [""] if hay == needle or hay.startswith(needle + " (deleted)") else [hay[len(needle):].removesuffix(" (deleted)")] if hay.startswith(needle + "/") else []
            for tail in tails:
                parts = [p for p in tail.split("/") if p not in ("", ".")]
                vague = ".." in parts or (cmdline and re.search(r"[*?\[{$\\]", tail))
                found.add((pid, "" if vague else "/".join(parts)))
    return [list(hit) for hit in sorted(found)]


def users_of(used: list[list[Any]], region: str) -> list[int]:
    """正在用 region(或它的上级、它里面任何一处)的进程号。"""
    return sorted({pid for pid, rel in used if paths_touch(rel, region)})


def region_of(rel: str, repo: str | None) -> str:
    """一块可删内容的「邻近范围」: 它所在的 git 仓; 不在仓里 = 条目下第一层目录(自己就在第一层 = 整个条目)。有程序在这个范围里干活 = 它可能正在用。"""
    return repo if repo is not None else rel.split("/")[0] if "/" in rel else ""


def scratch_usage(spec: dict[str, Any]) -> dict[str, Any]:
    """AIPOS-F332: 只读, 只问「这些目录有没有进程在用」, 不遍历目录内容。spec = {roots: [它们所在的声明根], paths: [目录], seconds}。
    返回 {processes_visible, pids: {目录: [进程号]}}; 看不到进程表 / 到时限 = processes_visible False。目录不在盘 = 没有进程在用。"""
    forms = {path: sorted({path, os.path.realpath(path)}) for path in spec["paths"]}
    prefixes = sorted({f for root in spec["roots"] for f in (root, os.path.realpath(root))} | {f for both in forms.values() for f in both})
    prefixes = [p for p in prefixes if not any(p != other and is_within(p, other) for other in prefixes)]
    processes = process_paths(prefixes, time.monotonic() + float(spec["seconds"]))
    ci = _is_case_insensitive()
    return {"processes_visible": processes is not None, "pids": {p: path_in_use(processes or [], both, ci) for p, both in forms.items()}}


def node_type(name: str, dir_fd: int | None = None) -> str:
    mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
    return "symlink" if stat.S_ISLNK(mode) else "dir" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "other"


def _read_ahead(path: str, dev: int, deadline: float) -> None:
    """AIPOS-F340 提速: 判定前先把一个条目的目录与属性按盘上顺序(逐层、按 inode 号)读一遍。逐个目录深入会让机械盘来回寻道, 列清单的时间几乎全花在那里;
    读过一遍后真正的遍历全在系统缓存里。开头一段快到不像在读盘 = 本来就在缓存里, 不必再读。只为快: 不产出任何判定, 不跟符号链接、不进别的文件系统, 读不了的留给真正的遍历去报。"""
    level = [(0, path)]
    started, done = time.monotonic(), 0
    while level:
        below: list[tuple[int, str]] = []
        found: list[tuple[int, str, bool]] = []
        for _ino, folder in sorted(level):
            if time.monotonic() > deadline:
                return
            try:
                with os.scandir(folder) as entries:
                    found += [(e.inode(), e.path, e.is_dir(follow_symlinks=False)) for e in entries]
            except OSError:
                continue
        for ino, name, folder in sorted(found):
            try:
                st = os.stat(name, follow_symlinks=False)
            except OSError:
                continue
            if folder and st.st_dev == dev:
                below.append((ino, name))
            done += 1
            if done == _AHEAD_PROBE and time.monotonic() - started < _AHEAD_PROBE * _CACHED_STEP:
                return
        level = below


def _scratch_item(fd: int, name: str, root_dev: int, deadline: float, rules: ContentRules | None = None, wanted: list[str] | None = None) -> dict[str, Any]:
    """一个条目的只读事实(不含归属)。读不出 = error。"""
    item: dict[str, Any] = {"type": "other", "size": 0, "files": 0, "mtime": 0, "fp": "", "git": [], "marker": None, "foreign": False,
                            "mount": False, "device": False, "error": None, "content": {}, "caches": [], "picks": [], "links": [], "trouble": [], "ident": []}
    try:
        name.encode("utf-8")
        item["type"] = node_type(name, fd)
        walk = _ScratchWalk(deadline, rules=rules, tolerant=True, wanted=wanted)
        top = os.stat(name, dir_fd=fd, follow_symlinks=False)
        walk.walk(fd, name, root_dev)
        if wanted is not None:
            item.update(packages=walk.packages, pointers=walk.pointers if item["type"] == "dir" else [""] if item["type"] == "symlink" else [])
        if item["type"] == "dir":
            inner = _open_dir(name, dir_fd=fd)
            try:
                item["marker"] = _read_scratch_marker(inner, os.fstat(inner))
                if wanted is not None:
                    item["tops"] = sorted(os.listdir(inner))
            finally:
                os.close(inner)
        item.update(size=walk.size, files=walk.files, mtime=walk.mtime, fp=walk.fingerprint(), git=walk.git, foreign=walk.foreign,
                    mount=walk.mount, device=walk.device, content=walk.content, caches=walk.cache_rows(), picks=walk.picks, links=walk.links, trouble=sorted(walk.trouble), ident=[top.st_dev, top.st_ino],
                    error="; ".join(list(walk.trouble.values())[:3]) or None)
    except (OSError, UnicodeError, ScratchChanged, RecursionError) as exc:
        item["error"] = f"{type(exc).__name__}: {exc}".encode("utf-8", "backslashreplace").decode("utf-8")
    return item


def scratch_scan(spec: dict[str, Any]) -> dict[str, Any]:
    """只读列举。spec = {roots: [{root, descend: [相对目录], skip: [相对目录], packages: 包名写法(只有发布目录才有)}], only_keys: [短键] | None, seconds, content: 分类声明(可缺 = 不分类)}。
    发布目录(AIPOS-F350)总是全部遍历(哪几版用于回退要一起看), 每项另有 packages / links_to(里面的符号链接实际指到哪) / tops(第一层的名字); 结果另有 unseen。
    descend = 其下另有已声明 run 的目录(不当一个条目, 往下一层列); skip = 另一个声明根。时限内没列完 = complete False。
    only_keys 点名时只遍历点到的条目; names 始终是全部条目的相对路径(只列名字, 供治理根侧分清引用指的是哪一个)。"""
    ci = _is_case_insensitive()
    deadline = time.monotonic() + float(spec["seconds"])
    only = set(spec["only_keys"]) if spec.get("only_keys") is not None else None
    rules = ContentRules(spec["content"]) if spec.get("content") else None
    out: dict[str, Any] = {"platform": platform.system(), "case_insensitive": ci, "home": os.path.expanduser("~"), "label": host_label(),
                           "complete": True, "processes_visible": True, "roots": []}
    reals = [os.path.realpath(r["root"]) for r in spec["roots"]]
    wanted = sorted({p for r in spec["roots"] for p in r.get("packages") or []})
    unseen: list[tuple[int, str]] | None = [] if wanted else None
    processes = process_paths(sorted(set(reals) | {r["root"] for r in spec["roots"]}), deadline, unseen)
    out["processes_visible"] = processes is not None
    if unseen is not None:
        out["unseen"] = _unseen(unseen, wanted)
    mounts = _mount_points()
    for want, real in zip(spec["roots"], reals):
        root = want["root"]
        entry: dict[str, Any] = {"root": root, "real": real, "present": os.path.isdir(root), "dev": 0, "ino": 0, "items": [], "names": [],
                                 "error": None}
        out["roots"].append(entry)
        if canonical_problem(root):
            entry["error"] = canonical_problem(root)
            continue
        if not entry["present"]:
            continue
        descend = {path_norm(d, ci) for d in want.get("descend") or []}
        skip = {path_norm(d, ci) for d in want.get("skip") or []}

        def visit(fd: int, prefix: str) -> None:
            for name in sorted(os.listdir(fd)):
                rel = f"{prefix}{name}"
                flat = path_norm(rel, ci)
                if flat in skip:
                    continue
                if flat in descend and stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    inner = _open_dir(name, dir_fd=fd)
                    try:
                        visit(inner, rel + "/")
                    finally:
                        os.close(inner)
                    continue
                entry["names"].append(rel)
                if only is not None and want.get("packages") is None and scratch_key(root, rel) not in only:
                    continue
                if time.monotonic() > deadline:
                    raise ScratchTimeUp()
                if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    _read_ahead(f"{real}/{rel}", entry["dev"], deadline)
                item = {"rel": rel, **_scratch_item(fd, name, entry["dev"], deadline, rules, want.get("packages"))}
                if "pointers" in item:
                    there = {os.path.realpath(f"{real}/{rel}/{p}" if p else f"{real}/{rel}") for p in item.pop("pointers")}
                    item["links_to"] = sorted(t for t in there if any(is_within(t, r) for r in reals) and not is_within(t, f"{real}/{rel}"))
                item["mounts"] = [m[len(f"{real}/{rel}/"):] for m in mounts if is_within(m, f"{real}/{rel}")]
                item["mount"] = item["mount"] or bool(item["mounts"])
                forms = sorted({f"{root}/{rel}", f"{real}/{rel}"})
                item["pids"] = path_in_use(processes or [], forms, ci)
                item["used"] = used_inside(processes or [], forms, ci)
                entry["items"].append(item)

        try:
            fd = open_dir_chain(real)
            try:
                st = os.fstat(fd)
                entry.update(dev=st.st_dev, ino=st.st_ino)
                visit(fd, "")
            finally:
                os.close(fd)
        except ScratchTimeUp:
            out["complete"] = False
            break
        except (OSError, UnicodeError) as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
            out["complete"] = False
    return out


def _unseen(processes: list[tuple[int, str]], wanted: list[str]) -> dict[str, Any]:
    """看不到打开了哪些文件的他人进程: {count, users, names: 命令行里只写了文件名、说不清在哪个目录的包名}。"""
    users, names = set(), set()
    for pid, command in processes:
        try:
            users.add(pwd.getpwuid(os.stat(f"/proc/{pid}").st_uid).pw_name)
        except (OSError, KeyError):
            users.add("?")
        for token in re.split(r"[\s=:,;]+", command):
            if token and not token.startswith("/") and any(fnmatch.fnmatchcase(posixpath.basename(token), p) for p in wanted):
                names.add(posixpath.basename(token))
    return {"count": len(processes), "users": sorted(users), "names": sorted(names)}


# ---------------------------------------------------------------------------
# AIPOS-F350: 启动配置引用 / 另一台主机上的保留包(都只读)
# ---------------------------------------------------------------------------

_WORD = re.compile(r"[\w.-]+")


def scratch_refs(spec: dict[str, Any]) -> dict[str, Any]:
    """启动配置里写到了哪些名字。spec = {places: [文件或目录, 目录逐层看], shallow: [只看第一层的目录], names: [目录名], file_bytes: 单个文件最多读多少, seconds}。
    名字整个对得上就算(「变量/目录名」这样拼出来的路径也认得); 符号链接看它指到的路径。只回 {complete, hits: [[名字, 来源]], unreadable: [读不出的位置]}, 不回内容。"""
    deadline = time.monotonic() + float(spec["seconds"])
    names, limit = set(spec["names"]), int(spec["file_bytes"])
    odd = [n for n in names if not _WORD.fullmatch(n) or n.endswith(".")]
    hits: set[tuple[str, str]] = set()
    unreadable: set[str] = set()
    seen: set[tuple[int, int]] = set()
    complete = True

    def told(text: str, source: str) -> None:
        words = {w for found in _WORD.findall(text) for w in (found, found.rstrip("."))}
        hits.update((n, source) for n in names & words)
        hits.update((n, source) for n in odd if n in text)

    def look(path: str, depth: int) -> None:
        nonlocal complete
        if time.monotonic() > deadline:
            complete = False
            return
        try:
            if os.path.islink(path):
                told(f"{os.readlink(path)}\n{os.path.realpath(path)}", path)
            st = os.stat(path)
            if (st.st_dev, st.st_ino) in seen:
                return
            if stat.S_ISDIR(st.st_mode):
                if depth:
                    seen.add((st.st_dev, st.st_ino))
                    for name in sorted(os.listdir(path)):
                        look(f"{path}/{name}", depth - 1)
            elif stat.S_ISREG(st.st_mode):
                seen.add((st.st_dev, st.st_ino))
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
                with os.fdopen(fd, "rb") as handle:
                    data = handle.read(limit + 1)
                if b"\0" not in data[:4096]:
                    if len(data) > limit:
                        unreadable.add(path)
                    told(data.decode("utf-8", "replace"), path)
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError:
            unreadable.add(path)

    for place in spec["places"]:
        look(os.path.expanduser(place), 6)
    for place in spec["shallow"]:
        look(place, 1)
    try:
        table = subprocess.run(["crontab", "-l"], stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=20)
        told(table.stdout, "crontab -l")
    except (OSError, subprocess.SubprocessError):
        unreadable.add("crontab -l")
    return {"complete": complete, "hits": [list(h) for h in sorted(hits)], "unreadable": sorted(unreadable)}


def scratch_find(spec: dict[str, Any]) -> dict[str, Any]:
    """在保留位置里找大小正好是这几个的普通文件(不跟符号链接、不进别的文件系统)。spec = {places: [目录], sizes: [字节], seconds}。
    返回 {complete, places: {目录: {real, error, files: [[相对路径, 身份]]}}}。"""
    deadline, sizes = time.monotonic() + float(spec["seconds"]), set(spec["sizes"])
    out: dict[str, Any] = {"complete": True, "places": {}}
    for place in spec["places"]:
        entry: dict[str, Any] = {"real": os.path.realpath(place), "error": None, "files": []}
        out["places"][place] = entry

        def visit(fd: int, prefix: str, dev: int) -> None:
            for name in sorted(os.listdir(fd)):
                if time.monotonic() > deadline:
                    raise ScratchTimeUp()
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode) and st.st_dev == dev:
                    try:
                        inner = _open_dir(name, dir_fd=fd)
                    except PermissionError:
                        continue  # 看不到的地方 = 那里没有副本
                    try:
                        visit(inner, f"{prefix}{name}/", dev)
                    finally:
                        os.close(inner)
                elif stat.S_ISREG(st.st_mode) and st.st_size in sizes:
                    entry["files"].append([prefix + name, file_ident(st)])

        try:
            fd = open_dir_chain(entry["real"])
            try:
                visit(fd, "", os.fstat(fd).st_dev)
            finally:
                os.close(fd)
        except ScratchTimeUp:
            out["complete"] = False
            break
        except (OSError, UnicodeError) as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
    return out


def _git_run(*args: str, timeout: float, feed: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    """只读跑一条 git: 不带调用方的 GIT_* 环境, 不写索引, 不触发钩子与文件监视, 不经任何协议取对象(不联网), 不认替换对象。退出码非 0 = OSError。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1")
    proc = subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
                          capture_output=True, input=feed if feed is not None else b"", env=env, timeout=timeout)
    if proc.returncode != 0:
        raise OSError(errno.EIO, (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()[:300] or f"git exit {proc.returncode}")
    return proc


def _git_read(cwd: str, *args: str, timeout: float) -> str:
    return _git_run("-C", cwd, *args, timeout=timeout).stdout.decode("utf-8", "replace")


def git_protection(item: str, repo: str, deadline: float) -> str | None:
    """条目内一处 git 仓为什么不能删: worktree(登记在条目外的仓)/ has_worktrees(别处有它的工作树)/ dirty / unpushed / unreadable;
    None = 工作区干净且全部提交都在某个远端跟踪分支里(或从无提交)。只读, 不碰索引。"""
    admin = os.path.join(repo, ".git")
    bare = not os.path.lexists(admin)
    try:
        if os.path.islink(admin):
            return "unreadable"
        if not bare and os.path.isfile(admin):
            with open(admin, encoding="utf-8", errors="surrogateescape") as handle:
                target = handle.read(4096).strip()
            target = target[len("gitdir:"):].strip() if target.startswith("gitdir:") else ""
            real = os.path.realpath(os.path.join(repo, target)) if target else ""
            if not real or not is_within(real, os.path.realpath(item)):
                return "worktree"
        else:
            trees = os.path.join(repo if bare else admin, "worktrees")
            for name in os.listdir(trees) if os.path.isdir(trees) else []:
                with open(os.path.join(trees, name, "gitdir"), encoding="utf-8", errors="surrogateescape") as handle:
                    where = os.path.realpath(handle.read(4096).strip())
                if os.path.lexists(where) and not is_within(where, os.path.realpath(item)):
                    return "has_worktrees"
        left = lambda: max(1.0, min(30.0, deadline - time.monotonic()))  # noqa: E731
        if not bare and _git_read(repo, "status", "--porcelain", "--untracked-files=all", timeout=left()).strip():
            return "dirty"
        if _git_read(repo, "rev-list", "-n1", "--all", "--not", "--remotes", timeout=left()).strip():
            return "unpushed"
        try:
            _git_read(repo, "rev-parse", "--verify", "-q", "HEAD^{commit}", timeout=left())
        except OSError:
            return None  # 从无提交
        return "unpushed" if _git_read(repo, "rev-list", "-n1", "HEAD", "--not", "--remotes", timeout=left()).strip() else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unreadable"


# ---------------------------------------------------------------------------
# AIPOS-F342: 到期草稿里删什么、留什么(只读; 真正的删除仍是 scratch_delete)
# ---------------------------------------------------------------------------

#: git 自己会放在管理目录里的文件; 多出任何别的(钩子、进行中的合并、子模块、工作树登记、自己放进去的文件)= 证明不了
_GIT_OWN_FILE = re.compile(r"HEAD|config|description|index|packed-refs|shallow|ORIG_HEAD|FETCH_HEAD|COMMIT_EDITMSG|gc\.log|hooks/[^/]+\.sample|info/(exclude|refs)|logs/(HEAD|refs/.+)|refs/.+"
                           r"|objects/([0-9a-f]{2}/[0-9a-f]{38}|info/(packs|alternates|commit-graph|commit-graphs/.+)|pack/(pack-[0-9a-f]{40}\.[a-z]+|multi-pack-index[^/]*))")
_LENDER_DEPTH = 3


def _flat(node: dict[str, Any], rel: str = "") -> dict[str, dict[str, Any]]:
    """一棵遍历结果里的全部非目录项: 相对路径 → 节点。"""
    if node["children"] is None:
        return {} if stat.S_ISDIR(node["kind"]) else {rel: node}
    return {k: v for name, child in node["children"].items() for k, v in _flat(child, f"{rel}/{name}" if rel else name).items()}


def _weigh(node: dict[str, Any], rel: str, sizes: dict[str, int]) -> None:
    """每个节点记上其下文件数与占用。"""
    inner = list((node["children"] or {}).items())
    for name, child in inner:
        _weigh(child, f"{rel}/{name}" if rel else name, sizes)
    node["files"] = sum(c["files"] for _n, c in inner) if inner or stat.S_ISDIR(node["kind"]) else 1
    node["bytes"] = sum(c["bytes"] for _n, c in inner) if inner else sizes.get(rel, 0)


def _alternates(objects: str) -> list[str]:
    """这个对象目录借用了哪些对象目录(真实路径)。"""
    try:
        with open(os.path.join(objects, "info", "alternates"), encoding="utf-8", errors="surrogateescape") as handle:
            lines = handle.read().splitlines()
    except (FileNotFoundError, NotADirectoryError):
        return []
    return [os.path.realpath(os.path.join(objects, line.strip())) for line in lines if line.strip() and not line.startswith("#")]


def _lent_by(repos: list[str]) -> set[str]:
    """这些仓借用着哪些对象目录。"""
    return {path for repo in repos for objects in (os.path.join(repo, ".git", "objects"), os.path.join(repo, "objects")) for path in _alternates(objects)}


def _lent_under(folders: list[str], deadline: float) -> set[str]:
    """folders 往下 _LENDER_DEPTH 层里找到的仓, 借用着哪些对象目录。"""
    lent: set[str] = set()
    level = folders
    for _depth in range(_LENDER_DEPTH):
        below: list[str] = []
        for folder in level:
            if time.monotonic() > deadline:
                raise ScratchTimeUp()
            try:
                with os.scandir(folder) as entries:
                    found = [e.path for e in entries if e.is_dir(follow_symlinks=False)]
            except FileNotFoundError:
                continue
            for path in found:
                admin = next((d for d in (os.path.join(path, ".git"), path) if os.path.isdir(os.path.join(d, "objects"))), None)
                if admin is None:
                    below.append(path)
                else:
                    lent.update(_alternates(os.path.join(admin, "objects")))
        level = below
    return lent


class _Official:
    """一个正式仓的只读视图: 它有哪些对象、分支与标签指着哪些提交。不可用(不在盘 / 落在草稿根里 / 自己借用别人的对象)= usable False。"""

    def __init__(self, path: str, roots: list[str], left: Any) -> None:
        self.path, self.usable = path, False
        try:
            self._load(roots, left)
        except OSError:
            self.usable = False  # 读不出的正式仓什么也证明不了

    def _load(self, roots: list[str], left: Any) -> None:
        path = self.path
        if not any(os.path.lexists(os.path.join(path, name)) for name in (".git", "HEAD")):
            return
        folder = _git_run("-C", path, "rev-parse", "--git-path", "objects", timeout=left()).stdout.decode("utf-8", "surrogateescape").rstrip("\n")
        objects = os.path.realpath(os.path.join(path, folder))
        if _alternates(objects) or any(is_within(objects, root) for root in roots):
            return
        self.usable = True
        self.objects = set(_git_run("-C", path, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)", timeout=left()).stdout.split())
        self.tips = _git_run("-C", path, "rev-list", "--no-walk", "--branches", "--tags", "--remotes", timeout=left()).stdout.split()
        self.refs = set(_git_run("-C", path, "for-each-ref", "--format=%(objectname)", timeout=left()).stdout.split())

    def covers(self, objects: set[bytes], tips: list[bytes], named: set[bytes], left: Any) -> bool:
        """这些对象它都有, 这些提交都在它的分支或标签的历史里, 这些标签对象它也有引用指着(只剩悬空对象不算: 会被 git 回收)。"""
        if not self.usable or not self.tips or objects - self.objects or named - self.refs:
            return False
        feed = b"".join([*(t + b"\n" for t in tips), *(b"^" + t + b"\n" for t in self.tips)])
        return not _git_run("-C", self.path, "rev-list", "-n1", "--stdin", timeout=left(), feed=feed).stdout.strip()


def _repo_gap(repo: str, node: dict[str, Any], nested: bool, officials: Any, lent: Any, left: Any) -> str | None:
    """这处 git 仓为什么不能证明「内容都在正式仓里」(原因码); None = 已证明。文件逐个算校验和与 HEAD 比, 不信索引里的记录, 也就不经过滤器。"""
    admin = (node["children"] or {}).get(".git")
    if admin is not None and not stat.S_ISDIR(admin["kind"]):
        return "git_worktree"
    own = _flat(admin if admin is not None else node)
    folder = os.path.join(repo, ".git") if admin is not None else repo
    for name, seen in own.items():
        if name.startswith("worktrees/"):
            return "git_has_worktrees"
        if name.startswith("modules/"):
            return "git_nested"
        if not stat.S_ISREG(seen["kind"]) or not _GIT_OWN_FILE.fullmatch(name) or (admin is None and name == "index"):
            return "git_extra"
    if nested:
        return "git_nested"
    if os.path.realpath(os.path.join(folder, "objects")) in lent():
        return "git_borrowed"

    def read(*args: str) -> bytes:
        done = _git_run("-C", repo, f"--git-dir={folder}", f"--work-tree={repo}", *args, timeout=left())
        if done.stderr.strip():  # 坏引用、缺对象之类只报警告不报错: 一样当作读不准
            raise OSError(errno.EIO, done.stderr.decode("utf-8", "replace")[:300])
        return done.stdout

    tips = read("rev-list", "--no-walk", "--all", "--reflog", "HEAD").split()
    objects = set(read("cat-file", "--batch-all-objects", "--batch-check=%(objectname)").split())
    named = {line.split()[1] for line in read("for-each-ref", "--format=%(objecttype) %(objectname)").splitlines() if not line.startswith(b"commit ")}
    if not any(official.covers(objects, tips, named, left) for official in officials()):
        return "git_unpushed"
    if admin is None:
        return None
    tree: dict[str, tuple[str, str]] = {}
    for line in read("ls-tree", "-r", "-z", "--full-tree", "HEAD").split(b"\0")[:-1]:
        meta, _tab, name = line.partition(b"\t")
        mode, _kind, sha = meta.decode("ascii").split()
        tree[os.fsdecode(name)] = (mode, sha)
    staged = {}
    for line in read("ls-files", "--stage", "-z", "--full-name").split(b"\0")[:-1]:
        meta, _tab, name = line.partition(b"\t")
        mode, sha, stage = meta.decode("ascii").split()
        staged[os.fsdecode(name)] = (mode, sha) if stage == "0" else ("", stage)
    files = {name: seen for name, seen in _flat(node).items() if not name.startswith(".git/") and name != SCRATCH_MARKER}
    tracked = {name: want for name, want in tree.items() if want[0] != "160000"}  # 子模块只记一个指针
    if staged != tree or set(tracked) - set(files):
        return "git_dirty"
    stems = {_stem(name) for name in tracked} - {""}
    for name in set(files) - set(tracked):  # 多出来的只能是可再生缓存; 名字像证据的, 须与某个入库文件同名(由它生成)
        if not files[name].get("drop") and not (files[name].get("fits") and _stem(name) in stems):
            return "git_dirty"
    for name in sorted(tracked, key=lambda n: files[n]["ino"]):
        if not _same_blob(os.path.join(repo, name), files[name], *tracked[name], left):
            return "git_dirty"
    return None


def _stem(name: str) -> str:
    """文件名里第一个点之前的部分。"""
    return re.match(r"[^.]*", posixpath.basename(name)).group(0)


def _same_blob(path: str, seen: dict[str, Any], mode: str, sha: str, left: Any) -> bool:
    if mode == "120000":
        return stat.S_ISLNK(seen["kind"]) and _git_object(b"blob", os.fsencode(os.readlink(path))) == sha
    if not stat.S_ISREG(seen["kind"]):
        return False
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC), "rb") as handle:
        if mode != ("100755" if os.fstat(handle.fileno()).st_mode & stat.S_IXUSR else "100644"):
            return False
        digest = hashlib.sha1(f"blob {seen['size']}\0".encode("ascii"))
        while chunk := handle.read(1 << 20):
            left()
            digest.update(chunk)
    return digest.hexdigest() == sha


def expired_plan(base: str, want: dict[str, Any], deadline: float) -> dict[str, Any]:
    """一个到期草稿目录里删什么、留什么(只读)。留下: 安装包、签名材料、日志与报告(HELD, 按名字认; 目录命中 = 其下全部), 被引用的文件,
    证明不了内容都在正式仓里的 git 仓(整个), 以及认不出是什么的文件(AIPOS-F346: 原始取证常常名字不像证据)。删除: 可再生的缓存、已证明的 git 仓、源码与脚本、链接。want = {fp, content, official: [正式仓], roots: [草稿根], pointed: [被引用的文件], memo: 几个目录共用的正式仓与借用情况}。
    返回 {changed, kept: [[相对路径, 原因码, 文件数, 占用]], removed: [[相对路径, clone | files, 文件数, 占用]], keep: 交给删除的保留清单, whole: 要一口气删完的仓, unfinished: 有仓没来得及查}。"""
    ci = _is_case_insensitive()
    parent = open_dir_chain(os.path.dirname(base))
    try:
        walk = _ScratchWalk(deadline, keep_tree=True, rules=ContentRules(want["content"]))
        top = walk.walk(parent, os.path.basename(base), os.fstat(parent).st_dev)
    finally:
        os.close(parent)
    out: dict[str, Any] = {"changed": walk.fingerprint() != want["fp"], "kept": [], "removed": [], "keep": [], "whole": [], "unfinished": False}
    if out["changed"]:
        return out
    _weigh(top, "", walk.sizes)
    pointed = {path_norm(p, ci) for p in want["pointed"]}
    found = {rel for rel in walk.git if posixpath.basename(rel) != ".git" or posixpath.dirname(rel) not in walk.git}
    below = lambda rel, outer: rel != outer and (not outer or rel.startswith(outer + "/"))  # noqa: E731
    repos = {rel: any(below(other, rel) for other in found) for rel in found if not any(below(rel, other) for other in found)}
    memo = want["memo"]

    def left() -> float:
        rest = deadline - time.monotonic()
        if rest <= 0:
            raise ScratchTimeUp()
        return rest

    def officials() -> list[_Official]:
        if "official" not in memo:
            memo["official"] = [_Official(path, want["roots"], left) for path in want["official"]]
        return memo["official"]

    def lent() -> set[str]:
        if "lent" not in memo:
            memo["lent"] = _lent_under(want["roots"], deadline) | _lent_by(want["official"])
        return memo["lent"] | _lent_by([os.path.join(base, rel) for rel in found])

    def gap(rel: str, node: dict[str, Any]) -> str | None:
        if any(below(p, path_norm(rel, ci)) for p in pointed):
            return "referenced"
        try:
            return _repo_gap(os.path.join(base, rel) if rel else base, node, repos[rel], officials, lent, left)
        except (ScratchTimeUp, subprocess.TimeoutExpired):
            out["unfinished"] = True
            return "time_limit"
        except (OSError, ValueError, subprocess.SubprocessError):
            return "git_unreadable"

    def visit(node: dict[str, Any], rel: str) -> str:
        """plain = 整个可删, other = 整个认不出要留(这两种由上层一并列出); told = 可删, 已列出; kept = 里面有留下的。"""
        why = "referenced" if path_norm(rel, ci) in pointed else node["class"] if node.get("class") in HELD and node["files"] else gap(rel, node) if rel in repos else None
        if why is None and rel in repos:
            out["removed"].append([rel, "clone", node["files"], node["bytes"]])
            out["whole"].append(rel)
            return "told"
        if why:
            out["kept"].append([rel, why, node["files"], node["bytes"]])
            return "kept"
        if node["children"] is None:
            return "other" if node.get("unknown") else "plain"
        inner = {f"{rel}/{name}" if rel else name: child for name, child in node["children"].items() if rel or name != SCRATCH_MARKER}
        states = {name: visit(child, name) for name, child in inner.items()}
        if rel and set(states.values()) <= {"plain"}:
            return "plain"
        if rel and set(states.values()) == {"other"}:
            return "other"
        out["removed"] += [[name, "files", inner[name]["files"], inner[name]["bytes"]] for name, state in states.items() if state == "plain"]
        out["kept"] += [[name, "other", inner[name]["files"], inner[name]["bytes"]] for name, state in states.items() if state == "other"]
        return "kept" if {"kept", "other"} & set(states.values()) else "told"

    visit(top, "")
    out["keep"] = [name for rel, *_facts in out["kept"] for name in ([rel] if rel else [n for n in top["children"] if n != SCRATCH_MARKER])]
    return out


def _tracked(folder: str, rels: list[str], deadline: float) -> list[str] | None:
    """一处 git 仓的索引里, 落在这些相对路径上(或其下)的文件; None = 读不出。只读索引, 不碰工作区, 不往上级找别的仓。"""
    admin = os.path.join(folder, ".git")
    if not os.path.lexists(admin) or os.path.islink(admin):
        return None
    found: list[str] = []
    try:
        for start in range(0, len(rels), 500):
            done = _git_run("-C", folder, f"--git-dir={admin}", f"--work-tree={folder}", "--literal-pathspecs", "ls-files", "-z", "--full-name", "--", *rels[start:start + 500],
                            timeout=max(1.0, min(120.0, deadline - time.monotonic())))
            if done.stderr.strip():
                return None
            found += [os.fsdecode(name) for name in done.stdout.split(b"\0") if name]
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return found


def tracked_parts(base: str, repos: dict[str, list[str]], every: list[str], deadline: float) -> dict[str, Any]:
    """AIPOS-F346: 要删的这些部分(every)里, 哪些文件受 git 跟踪。repos = {条目内的仓(相对目录): [它管着的部分]}; 包着整个条目的仓也查。
    返回 {files: [受跟踪的相对路径], unreadable: [读不出索引的仓所管的相对路径]}。"""
    out: dict[str, Any] = {"files": [], "unreadable": []}
    for repo, rels in repos.items():
        lead = repo + "/" if repo else ""
        found = _tracked(os.path.join(base, repo) if repo else base, [r[len(lead):] for r in rels], deadline)
        if found is None:
            out["unreadable"] += rels
        else:
            out["files"] += [lead + name for name in found]
    above = os.path.dirname(base)
    while every:
        if os.path.lexists(os.path.join(above, ".git")):
            lead = os.path.relpath(base, above) + "/"
            found = _tracked(above, [lead + r for r in every], deadline)
            if found is None:
                out["unreadable"] = every
            else:
                out["files"] += [name[len(lead):] for name in found]
        if above == os.path.dirname(above):
            break
        above = os.path.dirname(above)
    return out


def scratch_inspect(spec: dict[str, Any]) -> dict[str, Any]:
    """只读补查。spec = {items: [{root, rel, stat: [条目内相对路径], git: [仓相对目录], tracked: 见 tracked_parts(可缺), expired: 见 expired_plan(可缺)}], seconds}。
    返回 {complete, items: [{root, rel, stat: {路径: [file | dir | missing | other, 占用字节]}, git: 原因 | None, tracked / expired: 各自的结果(没问 = 无此键)}]}。"""
    deadline = time.monotonic() + float(spec["seconds"])
    out: dict[str, Any] = {"complete": True, "items": []}
    for want in spec["items"]:
        if time.monotonic() > deadline:
            out["complete"] = False
            break
        base = os.path.join(os.path.realpath(want["root"]), want["rel"])
        kinds: dict[str, list[Any]] = {}
        for sub in want.get("stat") or []:
            current, kind, blocks = base, "dir", 0
            for part in sub.split("/"):
                current = os.path.join(current, part)
                try:
                    found = os.lstat(current)
                except OSError:
                    kind = "missing"
                    break
                mode, blocks = found.st_mode, getattr(found, "st_blocks", 0) * 512
                kind = "dir" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "other"
                if kind != "dir":
                    if current != os.path.join(base, sub):
                        kind = "other"
                    break
            kinds[sub] = [kind, blocks if kind == "file" else 0]
        problem = None
        for rel in want.get("git") or []:
            problem = git_protection(base, os.path.join(base, rel) if rel else base, deadline)
            if problem:
                break
        out["items"].append({"root": want["root"], "rel": want["rel"], "stat": kinds, "git": problem})
        if want.get("tracked"):
            out["items"][-1]["tracked"] = tracked_parts(base, want["tracked"], want["parts"], deadline)
        if want.get("expired"):
            try:
                out["items"][-1]["expired"] = expired_plan(base, want["expired"], deadline)
            except ScratchTimeUp:
                out["complete"] = False
            except (OSError, UnicodeError, ScratchChanged, RecursionError):
                out["items"][-1]["expired"] = {"changed": True}  # 看的时候正有别人在改
    return out


def _same_node(st: os.stat_result, node: dict[str, Any]) -> bool:
    size = 0 if stat.S_ISDIR(st.st_mode) else st.st_size
    return ((stat.S_IFMT(st.st_mode), st.st_dev, st.st_ino, size) == (node["kind"], node["dev"], node["ino"], node["size"])
            and (stat.S_ISDIR(st.st_mode) or st.st_mtime_ns == node["mtime_ns"]))


def _remove_seen(parent_fd: int, name: str, node: dict[str, Any], rel: str, keep: set[str], freed: dict[str, int], ci: bool, until: float | None = None,
                 stop: tuple[float, set[str]] | None = None) -> bool:
    """只删刚才复核时看见的那些条目(逐级基于目录描述符, 每一步删前再认一次身份)。返回本条目是否已整个删掉(内有保留文件 = False)。
    until = 只删分类时认定可再生的文件(node["drop"]), 且最迟删到这一刻。stop = (最迟开始下一项的时刻, 一口气删完的目录): 半个 git 仓下次就证明不了了, 所以仓一旦开始就删完。"""
    if node.get("gone"):
        return True
    if path_norm(rel, ci) in keep or (until is not None and not stat.S_ISDIR(node["kind"]) and not node.get("drop")):
        return False
    st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if not _same_node(st, node):
        raise ScratchChanged(rel)
    if not stat.S_ISDIR(st.st_mode):
        if until is not None and freed["files"] % _SCRATCH_TICK == 0 and time.monotonic() > until:
            raise ScratchTimeUp()
        os.unlink(name, dir_fd=parent_fd)
        freed["bytes"] += node.get("blocks", 0) if st.st_nlink == 1 else 0
        freed["files"] += 1
        node["gone"] = True
        return True
    fd = _open_dir(name, dir_fd=parent_fd)
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (node["dev"], node["ino"]):
            raise ScratchChanged(rel)
        if stat.S_IMODE(opened.st_mode) & 0o700 != 0o700:
            os.fchmod(fd, stat.S_IMODE(opened.st_mode) | 0o700)
        empty = True
        for child in sorted(node["children"], key=lambda n: (n == SCRATCH_MARKER, n)):  # 归属标记最后删: 删到一半仍认得出
            child_rel = f"{rel}/{child}" if rel else child
            if stop is not None and time.monotonic() > stop[0]:
                raise ScratchTimeUp()
            empty = _remove_seen(fd, child, node["children"][child], child_rel, keep, freed, ci, until, None if stop is None or child_rel in stop[1] else stop) and empty
    finally:
        os.close(fd)
    if empty:
        os.rmdir(name, dir_fd=parent_fd)
        node["gone"] = True
    return empty


def _seen_files(node: dict[str, Any], rel: str = "") -> dict[str, tuple[Any, ...]]:
    """一次遍历里还没删的非目录项: 相对路径 → 身份。"""
    if node["children"] is None:
        return {} if node.get("gone") or stat.S_ISDIR(node["kind"]) else {rel: (node["kind"], node["dev"], node["ino"], node["size"], node["mtime_ns"])}
    return {k: v for name, child in node["children"].items() for k, v in _seen_files(child, f"{rel}/{name}" if rel else name).items()}


def _attach_blocks(node: dict[str, Any], rel: str, sizes: dict[str, int]) -> None:
    for name, child in (node["children"] or {}).items():
        _attach_blocks(child, f"{rel}/{name}" if rel else name, sizes)
    if node["children"] is None:
        node["blocks"] = sizes.get(rel, 0)


def _open_parent(want: dict[str, Any]) -> tuple[int, str, str]:
    """按计划打开一个条目的上级目录(逐级不跟符号链接): (描述符, 根的真实路径, 条目名)。根与预演时不同 / 路径不合规 = ScratchSkip。"""
    root, rel = str(want["root"]), str(want["rel"])
    if canonical_problem(root) or canonical_problem(f"{root}/{rel}") or not rel or not is_within(f"{root}/{rel}", root):
        raise ScratchSkip("path_refused")
    real = os.path.realpath(root)
    if real != want["real"]:
        raise ScratchSkip("root_changed")
    parts = rel.split("/")
    base = open_dir_chain(real)
    try:
        st = os.fstat(base)
        if (st.st_dev, st.st_ino) != (want["dev"], want["ino"]):
            raise ScratchSkip("root_changed")
        return open_dir_chain("/".join(parts[:-1]), base), real, parts[-1]
    finally:
        os.close(base)


def scratch_delete_one(want: dict[str, Any], deadline: float) -> dict[str, Any]:
    """按计划复核并删除一个条目。want = {root, real, dev, ino, rel, fp, keep: [保留文件]}。任何不符 = 不删。
    want 带 whole(到期草稿)= 到 deadline 就停在两项之间, whole 里的 git 仓不拆开删。
    返回 {root, rel, result: deleted | kept_files | skipped | partial | not_started, reason, detail, bytes, files}。"""
    ci = _is_case_insensitive()
    root, rel = str(want["root"]), str(want["rel"])
    out: dict[str, Any] = {"root": root, "rel": rel, "result": "skipped", "reason": "", "detail": "", "bytes": 0, "files": 0}
    freed = {"bytes": 0, "files": 0}
    if time.monotonic() > deadline:
        return {**out, "result": "not_started", "reason": "time_limit"}
    parent = -1
    try:
        parent, real, name = _open_parent(want)
        walk = _ScratchWalk(deadline, keep_tree=True)
        node = walk.walk(parent, name, want["dev"])
        if walk.fingerprint() != want["fp"]:
            raise ScratchSkip("changed")
        if walk.mount or any(is_within(m, f"{real}/{rel}") for m in _mount_points()):
            raise ScratchSkip("mount")
        if walk.foreign or walk.device or stat.S_ISLNK(node["kind"]):
            raise ScratchSkip("changed")
        forms = sorted({f"{root}/{rel}", f"{real}/{rel}"})
        processes = process_paths(forms)
        if processes is None:
            raise ScratchSkip("in_use_unknown")
        pids = path_in_use(processes, forms, ci)
        if pids:
            raise ScratchSkip("in_use", ", ".join(map(str, pids)))
        _attach_blocks(node, "", walk.sizes)
        keep = {path_norm(k, ci) for k in want.get("keep") or []}
        try:
            whole = _remove_seen(parent, name, node, "", keep, freed, ci, stop=(deadline, set(want["whole"])) if want.get("whole") is not None and "" not in want["whole"] else None)
        except (OSError, ScratchChanged, ScratchTimeUp, RecursionError) as exc:
            return {**out, "result": "partial" if freed["files"] else "skipped", "reason": "time_limit" if isinstance(exc, ScratchTimeUp) else "delete_stopped",
                    "detail": f"{type(exc).__name__}: {exc}", **freed}
        return {**out, "result": "deleted" if whole else "kept_files", **freed}
    except ScratchTimeUp:
        return {**out, "result": "not_started", "reason": "time_limit"}
    except ScratchSkip as exc:
        return {**out, "reason": exc.reason, "detail": exc.detail}
    except (OSError, UnicodeError, ScratchChanged, RecursionError) as exc:
        return {**out, "reason": "gone" if isinstance(exc, FileNotFoundError) else "changed", "detail": f"{type(exc).__name__}: {exc}"}
    finally:
        if parent >= 0:
            os.close(parent)


# ---------------------------------------------------------------------------
# AIPOS-F346: 只清条目里点到的部分(可再生缓存 / 与保留副本一致的构建副本), 其余一项不碰
# ---------------------------------------------------------------------------

_HASH_READ = 1 << 20


def _read_sha256(fd: int, limit: float) -> str:
    """一个已打开文件的 SHA-256。读完让系统放掉这些页: 几十 GB 的核对不该挤掉别人的缓存。"""
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while chunk := os.read(fd, _HASH_READ):
        digest.update(chunk)
        if time.monotonic() > limit:
            raise ScratchTimeUp()
    if hasattr(os, "posix_fadvise"):
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    return digest.hexdigest()


class _Held:
    """一个打开着的普通文件(逐级不跟符号链接), 身份须与看过的一致。"""

    def __init__(self, item: int, rel: str, ident: list[int]) -> None:
        above, self.name = posixpath.split(rel)
        self.rel, self.ident, self.fd = rel, ident, -1
        self.folder = open_dir_chain(above, item)
        try:
            self.fd = os.open(self.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=self.folder)
            self.check()
        except BaseException:
            self.close()
            raise

    def check(self) -> os.stat_result:
        """打开着的这个文件没变, 而且路径上现在仍是它。"""
        mine, there = os.fstat(self.fd), os.stat(self.name, dir_fd=self.folder, follow_symlinks=False)
        if not stat.S_ISREG(mine.st_mode) or file_ident(mine) != self.ident or file_ident(there) != self.ident:
            raise ScratchChanged(self.rel)
        return mine

    def close(self) -> None:
        for fd in (self.fd, self.folder):
            if fd >= 0:
                os.close(fd)


def scratch_hash(spec: dict[str, Any]) -> dict[str, Any]:
    """只读: 算点到的文件的 SHA-256。spec = {items: [{root, rel, files: [[条目内路径, 身份]]}], seconds: 过了就不再开始下一个, limit: 最迟到此}。
    返回 {hashes: [[root, rel, 路径, sha256 | None(与看到时不同或读不出)]]}; 没轮到的不在其中。"""
    soft, hard = time.monotonic() + float(spec["seconds"]), time.monotonic() + float(spec["limit"])
    out: list[list[Any]] = []
    todo = sorted((ident[1], want["root"], want["rel"], path, ident) for want in spec["items"] for path, ident in want["files"])
    for _ino, root, rel, path, ident in todo:
        if out and time.monotonic() > soft:
            break
        try:
            item = open_dir_chain(f"{os.path.realpath(root)}/{rel}")
            try:
                held = _Held(item, path, ident)
                try:
                    digest = _read_sha256(held.fd, hard)
                    held.check()
                finally:
                    held.close()
            finally:
                os.close(item)
        except ScratchTimeUp:
            break
        except (OSError, UnicodeError, ScratchChanged):
            digest = None
        out.append([root, rel, path, digest])
    return {"hashes": out}


def _clear_cache_part(item: int, part: dict[str, Any], dev: int, rules: ContentRules, ci: bool, deadline: float, freed: dict[str, int]) -> bool:
    """清一块可再生缓存: 按同一套认法重新认出它、指纹与预演一致才动; 认出它用的标志文件留到最后删(中途停下, 剩下的下次仍认得出)。返回是否一个不剩。"""
    rel = part["rel"]
    above, name = posixpath.split(rel)
    if any(rules.named(p) in HELD for p in above.split("/")):
        raise ScratchSkip("changed", above)
    folder = open_dir_chain(above, item)
    try:
        around = frozenset(os.listdir(folder))
        walk = _ScratchWalk(deadline, keep_tree=True, rules=rules)
        node = walk._folder(folder, name, dev, rel, _Place(around=around), os.stat(name, dir_fd=folder, follow_symlinks=False))
        cache = next((c for c in walk.caches if c["rel"] == rel and c["rule"]["id"] == part["rule"]), None)
        if cache is None or cache["hash"].hexdigest() != part["fp"]:
            raise ScratchSkip("changed")
        if cache["mount"] or walk.mount:
            raise ScratchSkip("mount")
        if cache["foreign"]:
            raise ScratchSkip("foreign")
        _attach_blocks(node, rel, walk.sizes)
        stay = {path_norm(k, ci) for k in part["keep"]}
        for keep in (stay | {path_norm(f"{rel}/{m}", ci) for m in cache["marks"]}, stay):
            gone = _remove_seen(folder, name, node, rel, keep, freed, ci, deadline)
        if not gone:
            after = _ScratchWalk(time.monotonic() + _RECHECK_SECONDS, keep_tree=True)
            now = _seen_files(after._folder(folder, name, dev, rel, None, os.stat(name, dir_fd=folder, follow_symlinks=False)), rel)
            lost = sorted(k for k, seen in _seen_files(node, rel).items() if now.get(k) != seen)
            if lost:  # 我们没动它: 别人这期间改了或删了
                raise ScratchChanged(", ".join(lost[:3]))
        return gone
    finally:
        os.close(folder)


def _remove_copy(item: int, part: dict[str, Any], limit: float, in_use: Any, freed: dict[str, int]) -> None:
    """删一个构建副本: 两份现在都重新读一遍, 大小与 SHA-256 都等于预演所见, 不是同一个文件; 删后再确认保留副本原样还在。"""
    copy = _Held(item, part["rel"], part["ident"])
    try:
        try:
            keep = _Held(item, part["keep"], part["keep_ident"])
        except (OSError, ScratchChanged) as exc:
            raise ScratchSkip("keep_changed", part["keep"]) from exc
        try:
            mine, other = copy.check(), keep.check()
            if (mine.st_dev, mine.st_ino) == (other.st_dev, other.st_ino) or mine.st_nlink != 1:
                raise ScratchSkip("hard_link")
            if mine.st_uid != os.getuid():
                raise ScratchSkip("foreign")
            for held, reason in ((keep, "keep_changed"), (copy, "changed")):
                if os.fstat(held.fd).st_size != part["ident"][2] or _read_sha256(held.fd, limit) != part["sha256"]:
                    raise ScratchSkip(reason, held.rel)
            os.close(copy.fd)  # 自己不再占着它
            copy.fd = -1
            in_use()
            there = os.stat(copy.name, dir_fd=copy.folder, follow_symlinks=False)
            if file_ident(there) != part["ident"] or there.st_nlink != 1:
                raise ScratchSkip("changed")
            try:
                keep.check()
            except (OSError, ScratchChanged) as exc:
                raise ScratchSkip("keep_changed", part["keep"]) from exc
            os.unlink(copy.name, dir_fd=copy.folder)
            freed["bytes"] += getattr(there, "st_blocks", 0) * 512
            freed["files"] += 1
            keep.check()
        finally:
            keep.close()
    finally:
        copy.close()


def scratch_clear_one(want: dict[str, Any], deadline: float) -> dict[str, Any]:
    """只清一个条目里的几部分。want = {root, real, dev, ino, rel, ident: [条目自己的设备号, inode], region: 见 region_of, content: 分类声明,
    parts: [{rel, rule, fp, keep: [其中要留下的文件]} 缓存 | {rel, keep: 保留副本, sha256, ident, keep_ident} 构建副本]}。每一部分各自复核, 不符 = 只跳过它。
    返回 {root, rel, chunk(原样带回), result, reason, detail, bytes, files, parts: [{rel, result, reason, detail, bytes, files}]}。"""
    ci = _is_case_insensitive()
    out: dict[str, Any] = {"root": want["root"], "rel": want["rel"], "chunk": want["chunk"], "result": "skipped", "reason": "", "detail": "", "bytes": 0, "files": 0, "parts": []}
    parent = item = -1
    try:
        parent, real, name = _open_parent(want)
        item = _open_dir(name, dir_fd=parent)
        st = os.fstat(item)
        if [st.st_dev, st.st_ino] != want["ident"]:
            raise ScratchSkip("changed")
        forms = sorted({f"{want['root']}/{want['rel']}", f"{real}/{want['rel']}"})
        rules = ContentRules(want["content"])

        def in_use() -> None:
            processes = process_paths(forms)
            if processes is None:
                raise ScratchSkip("in_use_unknown")
            pids = users_of(used_inside(processes, forms, ci), path_norm(want["region"], ci))
            if pids:
                raise ScratchSkip("in_use", ", ".join(map(str, pids)))

        for part in want["parts"]:
            freed = {"bytes": 0, "files": 0}
            told = {"rel": part["rel"], "result": "skipped", "reason": "", "detail": ""}
            try:
                if time.monotonic() > deadline:
                    raise ScratchTimeUp()
                if any(paths_touch(m[len(f) + 1:], part["rel"]) for m in _mount_points() for f in forms if is_within(m, f)):
                    raise ScratchSkip("mount")
                in_use()
                if "sha256" in part:
                    _remove_copy(item, part, deadline, in_use, freed)
                    told["result"] = "deleted"
                else:
                    told["result"] = "deleted" if _clear_cache_part(item, part, want["dev"], rules, ci, deadline, freed) else "kept_files"
            except ScratchSkip as exc:
                told.update(reason=exc.reason, detail=exc.detail)
            except ScratchTimeUp:
                told.update(result="partial" if freed["files"] else "not_started", reason="time_limit")
            except (OSError, UnicodeError, ScratchChanged, RecursionError) as exc:
                told.update(result="partial" if freed["files"] else "skipped", detail=f"{type(exc).__name__}: {exc}",
                            reason="delete_stopped" if freed["files"] else "gone" if isinstance(exc, FileNotFoundError) else "changed")
            out["parts"].append({**told, **freed})
    except ScratchSkip as exc:
        return {**out, "reason": exc.reason, "detail": exc.detail}
    except (OSError, UnicodeError, ScratchChanged) as exc:
        return {**out, "reason": "gone" if isinstance(exc, FileNotFoundError) else "changed", "detail": f"{type(exc).__name__}: {exc}"}
    finally:
        for fd in (item, parent):
            if fd >= 0:
                os.close(fd)
    out.update(bytes=sum(p["bytes"] for p in out["parts"]), files=sum(p["files"] for p in out["parts"]))
    undone = next((p for p in out["parts"] if p["result"] not in ("deleted", "kept_files")), None)
    if undone is None:
        out["result"] = "kept_files"
    else:
        out.update(result="partial" if out["files"] else undone["result"], reason=undone["reason"], detail=undone["detail"])
    return out


def scratch_delete(spec: dict[str, Any], emit: Any) -> int:
    """逐项执行删除计划, 每项完成即 emit(结果)(emit 抛或返回 False = 立即停, 后面的不删)。返回处理项数。"""
    deadline = time.monotonic() + float(spec["seconds"])
    for count, want in enumerate(spec["items"], start=1):
        # AIPOS-F339: 已归档的按归档清单逐文件删; AIPOS-F346: 带 parts = 只清条目里的这几部分
        one = scratch_reclaim_one if want.get("rows") is not None else scratch_clear_one if want.get("parts") is not None else scratch_delete_one
        if emit(one({**want, "content": spec.get("content")}, deadline)) is False:
            return count
    return len(spec["items"])


# ---------------------------------------------------------------------------
# AIPOS-F339: 归档 / 恢复 / 按归档清单回收(计划由治理根侧 scratch_archive 产出)。全部用标准库逐块读写, 不调 tar / stat / shasum / zstd:
# 两端系统自带命令的差异(GNU 与 BSD)与是否装了 zstd 都不影响结果。归档 = 分段 gzip 的标准 tar(稀疏文件用 GNU 稀疏格式 1.0), 可用系统 tar 解开。
# ---------------------------------------------------------------------------

_ARCHIVE_READ = 1 << 20
_ARCHIVE_BLOCK = 4096
_ZEROS = bytes(_ARCHIVE_READ)
_KEPT_SHOWN = 20
_DIR_FLAGS = 0o700


class ArchiveFault(Exception):
    """归档 / 恢复 / 核对停下的原因; code ∈ verbs.schema lybra_project_scratch.texts.*.archive.faults。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail.encode("utf-8", "backslashreplace").decode("utf-8")


def archive_fault(exc: BaseException) -> ArchiveFault:
    """读写中的错误归成一个停下原因。"""
    if isinstance(exc, ArchiveFault):
        return exc
    if isinstance(exc, ScratchTimeUp):
        return ArchiveFault("time_limit")
    if isinstance(exc, (ScratchChanged, FileNotFoundError)):
        return ArchiveFault("source_changed", str(exc))
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return ArchiveFault("no_space", str(exc))
    return ArchiveFault("io_error", f"{type(exc).__name__}: {exc}")


ARCHIVE_ERRORS = (ArchiveFault, ScratchTimeUp, ScratchChanged, OSError, UnicodeError, RecursionError)


def _open_target(spec: dict[str, Any]) -> int:
    """spec = {root, real, dev, ino, rel}: 核对根还是同一个, 再逐级不跟符号链接打开目标目录。"""
    root, rel = str(spec["root"]), str(spec["rel"])
    if not rel or canonical_problem(root) or canonical_problem(f"{root}/{rel}"):
        raise ArchiveFault("path_refused", f"{root}/{rel}")
    real = os.path.realpath(root)
    base = open_dir_chain(real)
    try:
        st = os.fstat(base)
        if real != spec["real"] or (st.st_dev, st.st_ino) != (spec["dev"], spec["ino"]):
            raise ArchiveFault("root_changed", root)
        return open_dir_chain(rel, base)
    except OSError as exc:
        raise ArchiveFault("target_missing" if isinstance(exc, FileNotFoundError) else "path_refused", f"{root}/{rel}") from exc
    finally:
        os.close(base)


def _data_runs(chunk: bytes, pos: int) -> Any:
    """chunk(在文件里起于 pos)中有内容的各段 (偏移, 字节); 整块为零的 4 KiB 跳过(稀疏文件的空洞, 打包与恢复都不写出)。"""
    size = len(chunk)
    if chunk == (_ZEROS if size == _ARCHIVE_READ else _ZEROS[:size]):
        return
    start = -1
    for at in range(0, size, _ARCHIVE_BLOCK):
        block = chunk[at:at + _ARCHIVE_BLOCK]
        if block == _ZEROS[:len(block)]:
            if start >= 0:
                yield pos + start, chunk[start:at]
            start = -1
        elif start < 0:
            start = at
    if start >= 0:
        yield pos + start, chunk[start:]


class _Manifest:
    """一个目录的逐项清单(只读, 全程基于目录描述符, 不跟符号链接)。"""

    def __init__(self, dev: int, spec: dict[str, Any]) -> None:
        self.dev, self.uid = dev, os.getuid()
        self.hash = bool(spec.get("hash"))
        self.deadline = time.monotonic() + float(spec["seconds"])
        self.known = {row["path"]: row for row in spec.get("known") or []}
        self.links: dict[tuple[int, int], dict[str, Any]] = {}
        self.faults: list[list[str]] = []
        self.skipped: list[str] = []
        self.git: list[str] = []

    def row(self, st: os.stat_result, path: str, kind: str) -> dict[str, Any]:
        if time.monotonic() > self.deadline:
            raise ScratchTimeUp()
        return {"path": path, "type": kind, "mode": 0o777 if kind == "link" else stat.S_IMODE(st.st_mode), "size": st.st_size if kind == "file" else 0,
                "mtime_ns": st.st_mtime_ns, "node": [st.st_dev, st.st_ino, st.st_ctime_ns, st.st_nlink if kind == "file" else 1],
                "blocks": getattr(st, "st_blocks", 0) * 512}

    def walk(self, fd: int, path: str) -> Any:
        yield self.row(os.fstat(fd), path, "dir")
        names = sorted(os.listdir(fd))
        if ".git" in names or {"HEAD", "objects", "refs"} <= set(names):
            self.git.append(path)
        for name in names:
            child = f"{path}/{name}" if path else name
            try:
                name.encode("utf-8")
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if st.st_dev != self.dev or st.st_uid != self.uid:
                    self.faults.append(["mount" if st.st_dev != self.dev else "foreign_owner", child])
                elif stat.S_ISDIR(st.st_mode):
                    inner = _open_dir(name, dir_fd=fd)
                    try:
                        yield from self.walk(inner, child)
                    finally:
                        os.close(inner)
                elif stat.S_ISLNK(st.st_mode):
                    link = os.readlink(name, dir_fd=fd)
                    link.encode("utf-8")
                    yield {**self.row(st, child, "link"), "link": link}
                elif stat.S_ISREG(st.st_mode):
                    yield self.file(fd, name, st, child)
                else:
                    self.skipped.append(child)
            except (UnicodeError, PermissionError):
                self.faults.append(["unreadable", child.encode("utf-8", "backslashreplace").decode("utf-8")])

    def file(self, fd: int, name: str, st: os.stat_result, path: str) -> dict[str, Any]:
        row = self.row(st, path, "file")
        first = self.links.setdefault((st.st_dev, st.st_ino), row) if st.st_nlink > 1 else row
        if first is not row:
            row["hardlink_to"] = first["path"]
        if not self.hash:
            if not os.access(name, os.R_OK, dir_fd=fd):
                raise PermissionError(errno.EACCES, "not readable")
            return row
        old = self.known.get(path)
        if first is not row:
            row.update(sha256=first["sha256"], extents=[])
        elif old and "sha256" in old and all(old[k] == row[k] for k in ("node", "size", "mtime_ns")):  # 上次中断前已算过, 之后没动过
            row.update(sha256=old["sha256"], extents=old["extents"])
        else:
            handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
            try:
                _same_file(handle, row)
                digest, extents, pos = hashlib.sha256(), [], 0
                while True:
                    chunk = os.read(handle, _ARCHIVE_READ)
                    if not chunk:
                        break
                    if time.monotonic() > self.deadline:
                        raise ScratchTimeUp()
                    digest.update(chunk)
                    for at, data in _data_runs(chunk, pos):
                        if extents and sum(extents[-1]) == at:
                            extents[-1][1] += len(data)
                        else:
                            extents.append([at, len(data)])
                    pos += len(chunk)
                _same_file(handle, row)
                if pos != row["size"]:
                    raise ScratchChanged(path)
            finally:
                os.close(handle)
            row.update(sha256=digest.hexdigest(), extents=extents)
        return row


def _same_file(handle: int, row: dict[str, Any]) -> None:
    st = os.fstat(handle)
    if [st.st_dev, st.st_ino, st.st_ctime_ns, st.st_nlink] != row["node"] or (st.st_size, st.st_mtime_ns) != (row["size"], row["mtime_ns"]):
        raise ScratchChanged(row["path"])


def scratch_manifest(spec: dict[str, Any], _payload: Any = None) -> Any:
    """只读: 逐项列出一个目录。spec = {root, real, dev, ino, rel, seconds, hash, known, context}。
    逐行 {path("" = 目录本身), type: dir | file | link, mode, size, mtime_ns, node, blocks[, link][, hardlink_to][, sha256, extents]};
    末行 {summary: {faults: [[原因, 路径]], skipped: [套接字 / 管道 / 设备, 不归档], git, pids, processes_visible}}(后三项只在 context 时查)。"""
    fd = _open_target(spec)
    try:
        listing = _Manifest(os.fstat(fd).st_dev, spec)
        for row in listing.walk(fd, ""):
            yield row, b""
    finally:
        os.close(fd)
    summary: dict[str, Any] = {"faults": listing.faults, "skipped": listing.skipped, "git": None, "pids": [], "processes_visible": True}
    if spec.get("context"):
        target = f"{spec['real']}/{spec['rel']}"
        summary["faults"] += [["mount", m] for m in _mount_points() if is_within(m, target)]
        for repo in listing.git:
            summary["git"] = summary["git"] or git_protection(target, os.path.join(target, repo) if repo else target, listing.deadline)
        used = scratch_usage({"roots": [spec["root"]], "paths": [f"{spec['root']}/{spec['rel']}"], "seconds": max(1.0, listing.deadline - time.monotonic())})
        summary.update(processes_visible=used["processes_visible"], pids=next(iter(used["pids"].values())))
    yield {"summary": summary}, b""


def _tar_header(row: dict[str, Any]) -> bytes:
    """一项的 tar 头(稀疏文件连同空洞表)。只由清单决定, 与主机、时刻无关: 断线后能从任一段接着打。"""
    info = tarfile.TarInfo(row["path"] or ".")
    info.mode, info.mtime = row["mode"], row["mtime_ns"] // 10**9
    if row["mtime_ns"] % 10**9:
        info.pax_headers["mtime"] = f"{row['mtime_ns'] // 10**9}.{row['mtime_ns'] % 10**9:09d}"
    table = b""
    if row["type"] == "dir":
        info.type = tarfile.DIRTYPE
    elif row["type"] == "link":
        info.type, info.linkname = tarfile.SYMTYPE, row["link"]
    elif row.get("hardlink_to"):
        info.type, info.linkname = tarfile.LNKTYPE, row["hardlink_to"]
    else:
        info.size = sum(size for _at, size in row["extents"])
        if info.size != row["size"]:
            runs = row["extents"] + ([] if row["extents"] and sum(row["extents"][-1]) == row["size"] else [[row["size"], 0]])
            table = "".join(f"{n}\n" for n in [len(runs), *(n for run in runs for n in run)]).encode("ascii")
            table += bytes(-len(table) % tarfile.BLOCKSIZE)
            info.pax_headers.update({"GNU.sparse.major": "1", "GNU.sparse.minor": "0", "GNU.sparse.name": row["path"], "GNU.sparse.realsize": str(row["size"])})
            info.name, info.size = "GNUSparseFile.0", info.size + len(table)
    return info.tobuf(tarfile.PAX_FORMAT, "utf-8", "surrogateescape") + table


def _tar_pieces(base_fd: int, rows: list[dict[str, Any]], skip: int) -> Any:
    """整个 tar 字节流里 skip 之后的部分, 逐块给出。"""
    pos = 0
    for row in rows:
        head = _tar_header(row)
        if pos + len(head) > skip:
            yield head[max(0, skip - pos):]
        pos += len(head)
        size = sum(n for _at, n in row.get("extents") or [])
        if not size:
            continue
        pad = -size % tarfile.BLOCKSIZE
        if pos + size + pad > skip:
            yield from _file_pieces(base_fd, row, max(0, skip - pos), pad)
        pos += size + pad
    yield bytes(2 * tarfile.BLOCKSIZE)[max(0, skip - pos):]


def _file_pieces(base_fd: int, row: dict[str, Any], skip: int, pad: int) -> Any:
    parent, name = posixpath.split(row["path"])
    folder = open_dir_chain(parent, base_fd)
    try:
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
    finally:
        os.close(folder)
    try:
        _same_file(handle, row)
        for at, size in row["extents"]:
            done = min(skip, size)
            skip -= done
            while done < size:
                piece = os.pread(handle, min(_ARCHIVE_READ, size - done), at + done)
                if not piece:
                    raise ScratchChanged(row["path"])
                yield piece
                done += len(piece)
        _same_file(handle, row)
    finally:
        os.close(handle)
    yield bytes(pad)[skip:]


def scratch_pack(spec: dict[str, Any], _payload: Any = None) -> Any:
    """按清单打包, 从第 segment 段起逐段给出({segment, bytes, sha256}, gzip 字节); 每段是独立的 gzip 成员, 依次相接即一个完整的 .tar.gz。
    spec = {root, real, dev, ino, rel, rows, segment, segment_bytes, seconds}; 末行 {segments: 总段数}。源文件与清单不符 = 停。"""
    deadline = time.monotonic() + float(spec["seconds"])
    index, size = int(spec["segment"]), int(spec["segment_bytes"])

    def packed(data: bytes) -> Any:
        blob = gzip.compress(data, 1, mtime=0)
        return {"segment": index, "bytes": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}, blob

    fd = _open_target(spec)
    try:
        held = bytearray()
        for piece in _tar_pieces(fd, spec["rows"], index * size):
            held += piece
            while len(held) >= size:
                if time.monotonic() > deadline:
                    raise ScratchTimeUp()
                yield packed(bytes(held[:size]))
                del held[:size]
                index += 1
        if held:
            yield packed(bytes(held))
            index += 1
    finally:
        os.close(fd)
    yield {"segments": index}, b""


def read_archive(stream: Any, rows: list[dict[str, Any]], sink: Any = None, deadline: float | None = None) -> None:
    """完整读一遍归档, 与清单逐项核对(顺序 / 路径 / 类型 / 权限 / 链接 / 大小 / SHA-256); 多一项少一项或任何不符 = ArchiveFault。
    sink = 边核对边写出(恢复)。大文件逐块读。"""
    expected = iter(rows)
    try:
        with gzip.GzipFile(fileobj=stream, mode="rb") as raw:
            with tarfile.open(fileobj=raw, mode="r:", encoding="utf-8", errors="surrogateescape") as tar:
                while True:
                    info = tar.next()
                    if info is None:
                        break
                    tar.members.clear()
                    _check_member(tar, info, next(expected, None), sink, deadline)
            while raw.read(_ARCHIVE_READ):
                continue
    except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile) as exc:
        raise ArchiveFault("archive_damaged", f"{type(exc).__name__}: {exc}") from exc
    left = next(expected, None)
    if left is not None:
        raise ArchiveFault("archive_damaged", left["path"])


def _check_member(tar: Any, info: Any, row: dict[str, Any] | None, sink: Any, deadline: float | None) -> None:
    kind = ("dir" if info.isdir() else "link" if info.issym() else "file" if info.isreg() or info.islnk() else "other")
    link = info.linkname if info.issym() or info.islnk() else ""
    if (row is None or (info.name, kind, info.mode, link) != (row["path"] or ".", row["type"], row["mode"], row.get("link") or row.get("hardlink_to") or "")
            or (info.isreg() and info.size != row["size"])):
        raise ArchiveFault("archive_damaged", info.name)
    if not info.isreg():
        if sink:
            sink.entry(row)
        return
    digest, pos = hashlib.sha256(), 0
    source = tar.extractfile(info)
    out = sink.open(row) if sink else -1
    try:
        while True:
            chunk = source.read(_ARCHIVE_READ)
            if not chunk:
                break
            if deadline is not None and time.monotonic() > deadline:
                raise ScratchTimeUp()
            digest.update(chunk)
            for at, data in _data_runs(chunk, pos) if sink else ():
                while data:
                    written = os.pwrite(out, data, at)
                    data, at = data[written:], at + written
            pos += len(chunk)
        if pos != row["size"] or digest.hexdigest() != row["sha256"]:
            raise ArchiveFault("archive_damaged", row["path"])
        if sink:
            sink.close(out, row)
    finally:
        if out >= 0:
            os.close(out)


class _Restorer:
    """往一个刚建的空目录里写出归档内容。符号链接最后建, 目录权限最后设: 写文件时路径上没有链接。"""

    def __init__(self, base: str) -> None:
        self.base = base
        self.dirs: list[dict[str, Any]] = []
        self.links: list[dict[str, Any]] = []

    def path(self, rel: str) -> str:
        if rel and (rel.startswith("/") or any(p in ("", ".", "..") for p in rel.split("/"))):
            raise ArchiveFault("path_refused", rel)
        return f"{self.base}/{rel}" if rel else self.base

    def entry(self, row: dict[str, Any]) -> None:
        target = self.path(row["path"])
        if row["type"] == "dir":
            self.dirs.append(row)
            if row["path"]:
                os.mkdir(target, _DIR_FLAGS)
        elif row["type"] == "link":
            self.links.append(row)
        else:
            os.link(self.path(row["hardlink_to"]), target)

    def open(self, row: dict[str, Any]) -> int:
        return os.open(self.path(row["path"]), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)

    def close(self, handle: int, row: dict[str, Any]) -> None:
        os.ftruncate(handle, row["size"])
        os.fchmod(handle, row["mode"])
        os.utime(handle, ns=(row["mtime_ns"], row["mtime_ns"]))

    def finish(self) -> None:
        for row in self.links:
            os.symlink(row["link"], self.path(row["path"]))
        for row in reversed(self.dirs):
            os.utime(self.path(row["path"]), ns=(row["mtime_ns"], row["mtime_ns"]))
            os.chmod(self.path(row["path"]), row["mode"])


def remove_own_tree(path: str) -> None:
    """删掉归档 / 恢复自己建的临时目录(先补回目录写权限; 不跟符号链接)。不用于源目录。"""
    if not os.path.lexists(path):
        return
    os.chmod(path, _DIR_FLAGS)
    for base, names, _files in os.walk(path):
        for name in names:
            if not os.path.islink(os.path.join(base, name)):
                os.chmod(os.path.join(base, name), _DIR_FLAGS)
    shutil.rmtree(path)


def manifest_diff(want: list[dict[str, Any]], have: list[dict[str, Any]], *, restored: bool = False) -> dict[str, list[str]]:
    """两份清单逐项比对 → {changed, missing, extra}(路径)。文件: 大小 / SHA-256 / 权限 / 修改时刻; 链接: 目标; 目录: 仍是目录。
    restored = 与恢复出来的副本比: 目录另比权限, 时刻容 1 微秒(有的文件系统只存到微秒)。"""
    found = {row["path"]: row for row in have}
    changed, missing = [], []
    for row in want:
        got = found.pop(row["path"], None)
        if got is None:
            missing.append(row["path"])
            continue
        same = got["type"] == row["type"] and got.get("link") == row.get("link")
        if same and row["type"] == "file":
            same = (got["size"], got["sha256"], got["mode"]) == (row["size"], row["sha256"], row["mode"])
            same = same and abs(got["mtime_ns"] - row["mtime_ns"]) < (1000 if restored else 1)
        elif same and restored and row["type"] == "dir":
            same = got["mode"] == row["mode"]
        if not same:
            changed.append(row["path"])
    return {"changed": changed, "missing": missing, "extra": list(found)}


def scratch_restore(spec: dict[str, Any], payload: Any = None) -> Any:
    """恢复到一个不存在或为空的目录: 先写到同级临时目录, 逐项复核一致后一次改名到位; 已有内容 = 拒, 不覆盖。
    spec = {root, real, dev, ino, rel, rows, bytes, tag, seconds, check_only}; payload = 归档字节流。末行 {restored: 项数, blocks: 实际占用}。"""
    parent, name = posixpath.split(str(spec["rel"]))
    deadline = time.monotonic() + float(spec["seconds"])
    if not name or canonical_problem(f"{spec['root']}/{spec['rel']}"):
        raise ArchiveFault("path_refused", f"{spec['root']}/{spec['rel']}")
    home = str(spec["real"])
    if parent:
        os.close(_open_target({**spec, "rel": parent}))
        home = f"{home}/{parent}"
    dest = f"{home}/{name}"
    if os.path.lexists(dest) and (os.path.islink(dest) or not os.path.isdir(dest) or os.listdir(dest)):
        raise ArchiveFault("restore_not_empty", dest)
    space = os.statvfs(home)
    if space.f_bavail * space.f_frsize < int(spec["bytes"]):
        raise ArchiveFault("no_space", home)
    if spec.get("check_only"):
        yield {"ready": True}, b""
        return
    temp = f"{home}/.lybra-restore-{spec['tag']}"
    remove_own_tree(temp)
    os.mkdir(temp, _DIR_FLAGS)
    try:
        sink = _Restorer(temp)
        read_archive(payload, spec["rows"], sink, deadline)
        sink.finish()
        st = os.stat(home)
        have = [row for row, _ in scratch_manifest({"root": home, "real": home, "dev": st.st_dev, "ino": st.st_ino, "rel": posixpath.basename(temp),
                                                    "hash": True, "seconds": max(1.0, deadline - time.monotonic())}) if "summary" not in row]
        diff = manifest_diff(spec["rows"], have, restored=True)
        wrong = [path for paths in diff.values() for path in paths]
        if wrong:
            raise ArchiveFault("restore_mismatch", ", ".join(p or "." for p in wrong[:5]))
        try:
            os.rename(temp, dest)
        except OSError as exc:
            raise ArchiveFault("restore_not_empty", dest) from exc
    except BaseException:
        remove_own_tree(temp)
        raise
    yield {"restored": len(have), "blocks": sum(row["blocks"] for row in have if not row.get("hardlink_to"))}, b""


ARCHIVE_OPS = {"manifest": scratch_manifest, "pack": scratch_pack, "restore": scratch_restore}


def scratch_reclaim_one(want: dict[str, Any], deadline: float) -> dict[str, Any]:
    """按归档清单逐文件删(rows = 刚核对过与归档一致的现状行); 目录只在空了以后 rmdir, 清单之外的一律不碰并报出来。
    返回形同 scratch_delete_one。任何一项与刚才核对的不一样 = 立即停。"""
    out: dict[str, Any] = {"root": want["root"], "rel": want["rel"], "result": "skipped", "reason": "", "detail": "", "bytes": 0, "files": 0}
    target = f"{want['real']}/{want['rel']}"
    listed = {row["path"] for row in want["rows"]}
    try:
        base = _open_target(want)
    except ArchiveFault as exc:
        return {**out, "reason": "gone" if exc.code == "target_missing" else exc.code, "detail": exc.detail}
    stop = ("", "")
    try:
        used = scratch_usage({"roots": [want["root"]], "paths": [f"{want['root']}/{want['rel']}"], "seconds": 60})
        pids = next(iter(used["pids"].values()))
        if pids or not used["processes_visible"]:
            return {**out, "reason": "in_use" if pids else "in_use_unknown", "detail": ", ".join(map(str, pids))}
        if any(is_within(m, target) for m in _mount_points()):
            return {**out, "reason": "mount"}
        try:
            for row in (r for r in want["rows"] if r["type"] != "dir"):
                if time.monotonic() > deadline:
                    stop = ("time_limit", "")
                    break
                if not _unlink_listed(base, row, out):
                    stop = ("changed", row["path"])
                    break
            for row in reversed([r for r in want["rows"] if r["type"] == "dir"]) if not stop[0] else ():
                _rmdir_listed(want, base, row["path"])
        except OSError as exc:
            stop = ("delete_stopped", f"{type(exc).__name__}: {exc}")
    finally:
        os.close(base)
    extra, left = [], []  # 删后复核: 重新看一遍盘上还剩什么
    for folder, names, files in os.walk(target):
        rel = os.path.relpath(folder, target)
        for name in files + names:
            path = name if rel == "." else f"{rel}/{name}"
            if path not in listed:
                extra.append(path)
            elif name in files or os.path.islink(os.path.join(folder, name)):
                left.append(path)
    if left and not stop[0]:
        stop = ("delete_stopped", left[0])
    kept = ", ".join(extra[:_KEPT_SHOWN]) + (f" (+{len(extra) - _KEPT_SHOWN})" if len(extra) > _KEPT_SHOWN else "")
    result = ("partial" if out["files"] else "skipped") if stop[0] else "kept_files" if os.path.lexists(target) else "deleted"
    return {**out, "result": result, "reason": stop[0], "detail": (stop[1] or kept).encode("utf-8", "backslashreplace").decode("utf-8")}


def _rmdir_listed(want: dict[str, Any], base: int, path: str) -> None:
    """目录只在空了以后删; 里面还有清单之外的东西 = 留着(删后复核会报出来)。"""
    parent, name = posixpath.split(path or str(want["rel"]))
    folder = -1
    try:
        folder = open_dir_chain(parent, base) if path else open_dir_chain(f"{want['real']}/{parent}")
        mode = stat.S_IMODE(os.fstat(folder).st_mode)
        if path and mode & _DIR_FLAGS != _DIR_FLAGS:
            os.fchmod(folder, mode | _DIR_FLAGS)
        os.rmdir(name, dir_fd=folder)
    except OSError as exc:
        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
            raise
    finally:
        if folder >= 0:
            os.close(folder)


def _unlink_listed(base: int, row: dict[str, Any], out: dict[str, Any]) -> bool:
    """删清单里的一个文件: 从目标目录起逐级不跟链接打开, 删前再认一次身份。已不在 = 当作已删; 不一样 = False。"""
    parent, name = posixpath.split(row["path"])
    folder = open_dir_chain(parent, base)
    try:
        st = os.stat(name, dir_fd=folder, follow_symlinks=False)
        dev, ino, ctime, nlink = row["node"]
        same = (st.st_dev, st.st_ino, st.st_mtime_ns) == (dev, ino, row["mtime_ns"]) and (nlink > 1 or st.st_ctime_ns == ctime)
        if not same or stat.S_ISLNK(st.st_mode) != (row["type"] == "link") or (row["type"] == "file" and st.st_size != row["size"]):
            return False
        mode = stat.S_IMODE(os.fstat(folder).st_mode)
        if mode & _DIR_FLAGS != _DIR_FLAGS:
            os.fchmod(folder, mode | _DIR_FLAGS)
        os.unlink(name, dir_fd=folder)
        out["files"] += 1
        out["bytes"] += st.st_blocks * 512 if st.st_nlink == 1 else 0
    except FileNotFoundError:
        return True
    finally:
        os.close(folder)
    return True


def _scratch_cli(args: argparse.Namespace) -> int:
    """跨机入口: 计划 JSON 从标准输入读一行(产品经 ssh 送入), 结果逐行 JSON, 末行 {"done": 项数}——没有末行 = 中途断了。
    scratch-delete 每报一项即等治理根侧回一行 "next"(= 该项结果已落记录)才动下一项: 断线或记录写不成即停。"""
    if os.name != "posix":
        print("DENY [SCRATCH_PLATFORM_UNSUPPORTED] only Linux and macOS are supported")
        return EXIT_DENY
    spec = json.loads(sys.stdin.buffer.readline().decode("utf-8"))

    def emit(row: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(row) + "\n")
        sys.stdout.flush()

    def emit_and_wait(row: dict[str, Any]) -> bool:
        emit(row)
        return sys.stdin.buffer.readline().strip() == b"next"

    stream = ARCHIVE_OPS.get(args.command[len("scratch-"):])
    if stream:  # AIPOS-F339: 行后可带 row["bytes"] 个原始字节; 停下 = 末行 {"fault": 原因, "detail"}
        try:
            for row, blob in stream(spec, sys.stdin.buffer):
                sys.stdout.buffer.write(json.dumps(row).encode("ascii") + b"\n" + blob)
                sys.stdout.buffer.flush()
        except ARCHIVE_ERRORS as exc:
            fault = archive_fault(exc)
            emit({"fault": fault.code, "detail": fault.detail})
            return EXIT_DENY
        count = 1
    elif args.command == "scratch-delete":
        count = scratch_delete(spec, emit_and_wait)
    else:
        emit({"scratch-scan": scratch_scan, "scratch-inspect": scratch_inspect, "scratch-usage": scratch_usage, "scratch-hash": scratch_hash, "scratch-refs": scratch_refs,
              "scratch-find": scratch_find}[args.command](spec))
        count = 1
    emit({"done": count})
    return EXIT_ALLOW


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="validation_root_helper.py", description="Lybra validation-root host-side check (AIPOS-F190)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("fingerprint", help="Print this host's fingerprint (hfp1:...) and host label; read-only")
    check = sub.add_parser("check", help="Judge one write target against the declared run directory on this host (realpath, fail-closed)")
    check.add_argument("--run-dir", required=True)
    check.add_argument("--path", required=True)
    check.add_argument("--expect-fingerprint", required=True)
    snap = sub.add_parser("snapshot", help="List files under directories (side-effect check); writes JSON to --out inside --run-dir")
    snap.add_argument("--run-dir", required=True)
    snap.add_argument("--out", required=True)
    snap.add_argument("paths", nargs="+")
    init = sub.add_parser("init-run", help="AIPOS-F191: create the empty directory chain <base>/<card>/<run-id> (mkdir only, 0700, refuse "
                                           "symlinks / non-directories / foreign owners / unwritable ancestors); command minted by the product")
    init.add_argument("--base", required=True)
    init.add_argument("--run-dir", required=True)
    init.add_argument("--expect-fingerprint", required=True)
    init.add_argument("--scratch-project", default=None, help="AIPOS-F331: project name for the ownership marker in the run directory")
    init.add_argument("--scratch-role", default=None, help="AIPOS-F331: role for the ownership marker")
    init.add_argument("--expires-at", required=True)
    init.add_argument("--seal", required=True)
    check.add_argument("--sim-udid", default=None, help="AIPOS-F194: judge a path inside this run's own simulator device directory "
                                                          "(~/Library/Developer/CoreSimulator/Devices/<udid>) instead of the run directory")
    for verb, text in (("sim-create", "AIPOS-F194: create this run's own simulator lybra-<card>-<run> in the default device set "
                                      "(xcrun simctl create), snapshot the Devices UDID list before/after, write evidence into the run directory"),
                       ("sim-verify", "AIPOS-F194: verify the Devices UDID list = before-create list + this run's simulator only"),
                       ("sim-delete", "AIPOS-F194: delete this run's simulator only (xcrun simctl delete <udid>) and verify only it is gone")):
        sp = sub.add_parser(verb, help=text)
        sp.add_argument("--run-dir", required=True)
        sp.add_argument("--expect-fingerprint", required=True)
        if verb == "sim-create":
            sp.add_argument("--device-type", required=True, help="Device type id (xcrun simctl list devicetypes)")
            sp.add_argument("--runtime", required=True, help="Runtime id (xcrun simctl list runtimes)")
    side = sub.add_parser("sys-snapshot", help="AIPOS-F194: snapshot Xcode's own writes in the Darwin user temp dir (top-level entries "
                                               "matching --pattern) before/after the run; evidence in the run directory, nothing deleted")
    side.add_argument("--run-dir", required=True)
    side.add_argument("--expect-fingerprint", required=True)
    side.add_argument("--phase", required=True, choices=("before", "after"))
    side.add_argument("--pattern", action="append", default=[])
    side.add_argument("--temp-dir", default=None, help="System temp dir (default: getconf DARWIN_USER_TEMP_DIR)")
    srcv = sub.add_parser("src-verify", help="AIPOS-F197: verify <run-dir>/src (delivered by `git archive <candidate> | tar -x`) hashes to the "
                                             "candidate's git tree (no uncommitted edits / wrong version); evidence in the run directory")
    srcv.add_argument("--run-dir", required=True)
    srcv.add_argument("--candidate", required=True)
    srcv.add_argument("--expect-tree", required=True)
    srcv.add_argument("--expect-fingerprint", required=True)
    srcv.add_argument("--seal", required=True)
    evm = sub.add_parser("evidence-manifest", help="AIPOS-F200: list this run's evidence files (declared evidence dirs; path / size / sha256) "
                                                   "with host fingerprint and seal into <run-dir>/.lybra-vr/evidence-manifest.json")
    evm.add_argument("--run-dir", required=True)
    evm.add_argument("--candidate", required=True)
    evm.add_argument("--expect-fingerprint", required=True)
    evm.add_argument("--include", action="append", default=[], help="Evidence dir relative to the run dir (repeatable; sealed)")
    evm.add_argument("--skip-ext", action="append", default=[], help="File extension not fetched (code files; repeatable; sealed)")
    evm.add_argument("--max-file-bytes", type=int, required=True)
    evm.add_argument("--max-total-bytes", type=int, required=True)
    evm.add_argument("--max-files", type=int, required=True)
    evm.add_argument("--seal", required=True)
    evb = sub.add_parser("evidence-bundle", help="AIPOS-F200: read-only; verify the run's evidence manifest and every listed file, then write a "
                                                 "tar stream (manifest.json + files/<path>) to stdout; any mismatch = DENY on stderr, exit 3")
    evb.add_argument("--run-dir", required=True)
    evb.add_argument("--expect-fingerprint", required=True)
    runc = sub.add_parser("run-cmd", help="AIPOS-F289: run one declared evidence command verbatim inside this run directory (cwd = run dir, "
                                          "/bin/sh -c); log into <run>/logs/<name>.log, exit code + log sha256 appended to "
                                          "<run>/.lybra-vr/evidence-commands.jsonl; last line CMD_ENTRY = report entry JSON")
    runc.add_argument("--run-dir", required=True)
    runc.add_argument("--expect-fingerprint", required=True)
    runc.add_argument("--name", required=True, help="Log name (cmd-<n>); log = <run>/logs/<name>.log")
    runc.add_argument("--command", dest="command_text", required=True, help="The declared command, rendered (placeholders filled), verbatim")
    runc.add_argument("--max-seconds", type=float, default=None, help="AIPOS-F336: stop the command after this many seconds (recorded exit 124)")
    dig = sub.add_parser("deliverable-digest", help="AIPOS-F291: executor side; digest one deliverable inside this run (file = sha256 of bytes; "
                                                    "directory = sha256 of its sorted entry list), append to <run>/.lybra-vr/deliverables.jsonl; "
                                                    "last line DELIVERABLE_ENTRY = return report entry JSON")
    dig.add_argument("--run-dir", required=True)
    dig.add_argument("--expect-fingerprint", required=True)
    dig.add_argument("--artifact", required=True, help="Deliverable path relative to the run directory")
    pull = sub.add_parser("deliverable-pull", help="AIPOS-F291: auditor side; copy the executor's deliverable (same host) into "
                                                   "<run>/deliverables/<item>/ only if its digest equals --expect-sha256 (from the return report); "
                                                   "every attempt is appended to <run>/.lybra-vr/deliverables.jsonl")
    pull.add_argument("--run-dir", required=True)
    pull.add_argument("--expect-fingerprint", required=True)
    pull.add_argument("--source-run-dir", required=True, help="The executor's run directory (validation-root declaration of the reviewed card)")
    pull.add_argument("--artifact", required=True, help="Deliverable path relative to the executor's run directory")
    pull.add_argument("--expect-sha256", required=True)
    pull.add_argument("--item", type=int, required=True, help="Deliverable number in the card's deliverable_checks (1-based)")
    cmp_ = sub.add_parser("compare", help="Compare two snapshots; exit 0 unchanged, 4 changed")
    cmp_.add_argument("before")
    cmp_.add_argument("after")
    for name, text in (("scratch-scan", "AIPOS-F331: list temporary directories under declared roots (read-only)"),
                       ("scratch-inspect", "AIPOS-F331: look up referenced files and git state inside listed items (read-only)"),
                       ("scratch-usage", "AIPOS-F332: tell which processes use the given directories, without walking them (read-only)"),
                       ("scratch-hash", "AIPOS-F346: SHA-256 of the given files inside listed items (read-only)"),
                       ("scratch-refs", "AIPOS-F350: which directory names the start-up configuration mentions (read-only; never prints contents)"),
                       ("scratch-find", "AIPOS-F350: files of the given sizes under the retained-package places (read-only)"),
                       ("scratch-delete", "AIPOS-F331: re-check and delete exactly the planned items"),
                       ("scratch-manifest", "AIPOS-F339: list one directory entry by entry, optionally with SHA-256 (read-only)"),
                       ("scratch-pack", "AIPOS-F339: stream one directory as gzip segments of a tar archive (read-only)"),
                       ("scratch-restore", "AIPOS-F339: restore an archive read from stdin into an empty directory")):
        scratch = sub.add_parser(name, help=text + "; the plan is JSON on stdin, sent by the product")
        scratch.add_argument("--expect-fingerprint", required=True)
    return parser


def _own_fingerprint_problem(expect: str) -> str | None:
    """主机指纹核对(check / init-run 同一口径): 返回 `[CODE] 原因` 或 None。"""
    if not is_fingerprint(expect):
        return f"[HOST_FINGERPRINT_INVALID] --expect-fingerprint {expect!r} 不是 hfp1 指纹"
    try:
        mine = host_fingerprint()
    except HostIdentityError as exc:
        return f"[HOST_IDENTITY_UNREADABLE] {exc}"
    if mine != expect:
        return f"[HOST_FINGERPRINT_MISMATCH] 本机指纹 {mine} ≠ 声明 {expect}(跨机调用, 本主机不是声明主机)"
    return None


def _init_run_cli(args: argparse.Namespace) -> int:
    problem = _own_fingerprint_problem(args.expect_fingerprint)
    if problem:
        print(f"DENY {problem}")
        return EXIT_DENY
    if not _SEAL_RE.match(args.seal or "") or not _ISO_Z_RE.match(args.expires_at or ""):
        print("DENY [INIT_SEAL_MISMATCH] --seal / --expires-at 形不合(命令须原样取自产品)")
        return EXIT_DENY
    if init_seal(args.base, args.run_dir, args.expect_fingerprint, args.expires_at) != args.seal:
        print("DENY [INIT_SEAL_MISMATCH] 参数与产品铸的封印不符(base / run 目录 / 指纹 / 到期被改动; 命令须原样取自产品, "
              "只能建本实例本卡本活动 run 的目录链)")
        return EXIT_DENY
    try:
        expires = calendar.timegm(time.strptime(args.expires_at, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        print(f"DENY [INIT_SEAL_MISMATCH] --expires-at {args.expires_at!r} 不是合法时刻")
        return EXIT_DENY
    if expires <= time.time():
        print(f"DENY [DECLARATION_EXPIRED] 声明已于 {args.expires_at} 到期(请顾问重新声明 / 起 run)")
        return EXIT_DENY
    result = init_run(args.base, args.run_dir)
    modes = result.get("modes") or {}
    for path in result.get("existing") or []:
        if is_within(path, args.base):
            print(f"exists {path} {modes.get(path, '')}".rstrip())
    for path in result.get("created") or []:
        print(f"mkdir  {path} {modes.get(path, '')}".rstrip())
    if not result["ok"]:
        print(f"DENY [{result['code']}] {result['reason']}")
        return EXIT_DENY
    evidence = posixpath.join(args.run_dir, INIT_EVIDENCE)
    verdict = judge_realpath(args.run_dir, evidence)
    if not verdict["allowed"]:
        print(f"DENY [{verdict['code']}] 证据落点 {verdict['reason']}")
        return EXIT_DENY
    record = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "host": host_label(), "fingerprint": args.expect_fingerprint,
              "base": args.base, "run_dir": args.run_dir, "created": result["created"], "existing": result["existing"], "modes": result["modes"]}
    try:
        os.makedirs(posixpath.dirname(evidence), mode=0o700, exist_ok=True)
        with open(evidence, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    except OSError as exc:
        print(f"ERROR [INIT_EVIDENCE_UNWRITABLE] {evidence}: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.scratch_project:  # AIPOS-F331 件④: run 目录写归属标记(只供辨认; 写不成不影响建目录)
        card, run_id = args.run_dir.split("/")[-2:]
        try:
            write_scratch_marker(args.run_dir, {"project": args.scratch_project, "task_id": card, "run_id": run_id,
                                                "role": args.scratch_role or "", "purpose": "validation_run", "created_at": record["at"]})
        except OSError as exc:
            print(f"WARN [SCRATCH_MARKER_UNWRITABLE] {args.run_dir}/{SCRATCH_MARKER}: {exc}")
    print(f"INIT_OK run_dir={args.run_dir} created={len(result['created'])} evidence={evidence}")
    return EXIT_ALLOW


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "fingerprint":
        try:
            print(f"{host_fingerprint()} host={host_label()}")
        except HostIdentityError as exc:
            print(f"ERROR [HOST_IDENTITY_UNREADABLE] {exc}", file=sys.stderr)
            return EXIT_ERROR
        return EXIT_ALLOW
    if args.command == "init-run":
        return _init_run_cli(args)
    if args.command == "src-verify":  # AIPOS-F197 件④
        problem = _own_fingerprint_problem(args.expect_fingerprint)
        if problem:
            print(f"DENY {problem}")
            return EXIT_DENY
        try:
            return _src_verify_cli(args)
        except OSError as exc:
            print(f"ERROR [HOST_IO_FAILED] {type(exc).__name__}: {exc}", file=sys.stderr)
            return EXIT_ERROR
    if args.command in ("evidence-manifest", "evidence-bundle"):  # AIPOS-F200
        problem = _own_fingerprint_problem(args.expect_fingerprint)
        if problem:
            print(f"DENY {problem}", file=sys.stderr if args.command == "evidence-bundle" else sys.stdout)
            return EXIT_DENY
        try:
            return _evidence_manifest_cli(args) if args.command == "evidence-manifest" else _evidence_bundle_cli(args)
        except OSError as exc:
            print(f"ERROR [HOST_IO_FAILED] {type(exc).__name__}: {exc}", file=sys.stderr)
            return EXIT_ERROR
    if args.command in ("run-cmd", "deliverable-digest", "deliverable-pull"):  # AIPOS-F289 件② / AIPOS-F291
        problem = _own_fingerprint_problem(args.expect_fingerprint)
        if problem:
            print(f"DENY {problem}")
            return EXIT_DENY
        handler = {"run-cmd": _run_cmd_cli, "deliverable-digest": _deliverable_digest_cli, "deliverable-pull": _deliverable_pull_cli}[args.command]
        try:
            return handler(args)
        except OSError as exc:
            print(f"ERROR [HOST_IO_FAILED] {type(exc).__name__}: {exc}", file=sys.stderr)
            return EXIT_ERROR
    if args.command.startswith("scratch-"):  # AIPOS-F331 / F339
        problem = _own_fingerprint_problem(args.expect_fingerprint)
        if problem:
            print(f"DENY {problem}")
            return EXIT_DENY
        return _scratch_cli(args)
    if args.command in ("sim-create", "sim-verify", "sim-delete", "sys-snapshot"):
        problem = _own_fingerprint_problem(args.expect_fingerprint)
        if problem:
            print(f"DENY {problem}")
            return EXIT_DENY
        handler = {"sim-create": _sim_create_cli, "sim-verify": _sim_verify_cli, "sim-delete": _sim_delete_cli,
                   "sys-snapshot": _sys_snapshot_cli}[args.command]
        try:
            return handler(args)
        except OSError as exc:
            print(f"ERROR [HOST_IO_FAILED] {type(exc).__name__}: {exc}", file=sys.stderr)
            return EXIT_ERROR
    if args.command == "check":
        problem = _own_fingerprint_problem(args.expect_fingerprint)
        if problem:
            print(f"DENY {problem}")
            return EXIT_DENY
        if args.sim_udid is not None:
            result = judge_sim_target(args.run_dir, args.sim_udid, args.path)
            print(f"{'ALLOW' if result['allowed'] else 'DENY'} [{result['code']}] {result['reason']}")
            return EXIT_ALLOW if result["allowed"] else EXIT_DENY
        result = judge_realpath(args.run_dir, args.path)
        print(f"{'ALLOW' if result['allowed'] else 'DENY'} [{result['code']}] {result['reason']}")
        return EXIT_ALLOW if result["allowed"] else EXIT_DENY
    if args.command == "snapshot":
        verdict = judge_realpath(args.run_dir, args.out)
        if not verdict["allowed"]:
            print(f"DENY [{verdict['code']}] --out {verdict['reason']}")
            return EXIT_DENY
        data = snapshot(list(args.paths))
        os.makedirs(posixpath.dirname(args.out), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1, sort_keys=True)
        print(f"snapshot {len(args.paths)} 个目录 → {args.out}")
        return EXIT_ALLOW
    try:
        with open(args.before, encoding="utf-8") as handle:
            before = json.load(handle)
        with open(args.after, encoding="utf-8") as handle:
            after = json.load(handle)
    except (OSError, ValueError) as exc:
        print(f"ERROR [SNAPSHOT_UNREADABLE] {exc}", file=sys.stderr)
        return EXIT_ERROR
    lines = compare(before, after)
    for line in lines:
        print(line)
    print(f"{'CHANGED' if lines else 'UNCHANGED'} {len(lines)} 处")
    return EXIT_CHANGED if lines else EXIT_ALLOW


if __name__ == "__main__":
    sys.exit(main())
