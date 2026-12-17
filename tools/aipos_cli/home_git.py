"""AIPOS-226 (governance home, Slice 2 / Phase 2a) — one-shot, transparent home git setup.

The governance home (the survivable container of per-project truth subtrees) is best run as a
user-managed, git-versioned, remote-backed repository. `lybra home git-init` is the Owner's
one-shot path to version it: `git init` -> write a home `.gitignore` -> `git add` truth ->
initial `git commit`. It is **welded gate-not-engine**:

  - It is an Owner CLI/TUI action only — the read-only copilot (role="copilot", scopes []) can
    never invoke it.
  - It is a SINGLE on-demand action. There is NO background, scheduler, on-change hook,
    auto-commit, or auto-push.
  - It NEVER configures a remote and NEVER pushes. It only PRINTS the exact `git remote add` +
    `git push` commands for the Owner to run with their own URL (M2).

Implemented with the stdlib only: it shells **system git** via `subprocess` (no Python
third-party import, so the zero-dep gate core / acceptance third-party-import probe stay green).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any




# The home .gitignore IGNORES ephemeral/local-only artifacts; it deliberately does NOT ignore
# truth — `*/5_tasks/`, `*/governance/`, `*/stage_archive/`, and `project.json` are TRACKED so
# the governance home is fully versioned/remote-backed.
HOME_GITIGNORE = """\
# Lybra governance home .gitignore (AIPOS-226).
# Ignores local-only / ephemeral artifacts. It TRACKS truth — 5_tasks/, governance/,
# stage_archive/, and project.json are versioned (do NOT add them here).
.lybra/local/
*.tgz
__pycache__/
*.pyc
.DS_Store
"""

_COMMIT_MESSAGE = "chore(home): initialize Lybra governance home"


def is_git_repo(home_root: str | Path) -> bool:
    return (Path(home_root).expanduser().resolve() / ".git").exists()


def git_repo_ancestor(path: str | Path) -> Path | None:
    """Walk up from `path` looking for a `.git` dir; return the repo root, or None.

    AIPOS-226 §3: this is how `lybra home git-init` detects it is already INSIDE an existing
    git repo (e.g. the Owner's `ai-project-os` repo, topology C) and refuses to nest a new one.
    """
    current = Path(path).expanduser().resolve()
    if current.is_file():
        current = current.parent
    for candidate in [current, *current.parents]:
        if (candidate / ".git").exists():
            return candidate
    return None


def plan_home_git_init(target: str | Path, actor: str = "owner") -> dict[str, Any]:
    """Pure plan (no subprocess) of the one-shot init: gitignore + exact commands + push hint.

    `target` is the resolved directory to version — the home root (topology A) or a project
    root `<home>/<project>` (topology B). The commit carries an explicit, non-anonymous
    identity (`-c user.name=<actor> -c user.email=<actor>@lybra.local`) without mutating any
    global git config. The push hint is informational only — `git-init` never runs it.
    """
    # AIPOS-F312: 治理仓永远停 main(治理提交门 governance_guardrails 硬校验, 单源 MAIN_BRANCH); 显式 -b <MAIN_BRANCH>,
    # 不依赖机器的 init.defaultBranch(缺省 master 的机器上官方接入向导 Step 2 会直接 BLOCK 且无 main 可切)
    from tools.aipos_cli.governance_guardrails import MAIN_BRANCH

    home = Path(target).expanduser().resolve()
    return {
        "home": str(home),
        "gitignore": HOME_GITIGNORE,
        "commands": [
            ["git", "init", "-b", MAIN_BRANCH],
            ["git", "add", "."],
            [
                "git",
                "-c",
                f"user.name={actor}",
                "-c",
                f"user.email={actor}@lybra.local",
                "commit",
                "-m",
                _COMMIT_MESSAGE,
            ],
        ],
        "push_hint": [
            "git remote add origin <YOUR_REMOTE_URL>",
            "git push -u origin HEAD",
        ],
    }


def execute_home_git_init(target: str | Path, *, actor: str = "owner") -> dict[str, Any]:
    """Run the one-shot local init in the resolved target. NEVER configures a remote or pushes.

    `target` is the home root (topology A) or `<home>/<project>` (topology B, via --project).

    Raises FileExistsError if:
      - the target is itself already a git repo (refuse rather than re-init), OR
      - the target is already INSIDE an existing git repo (AIPOS-226 §3 — Lybra will not nest a
        repo; this is what makes the Owner dogfood topology C safe: inside `ai-project-os` it
        detects the ancestor repo and declines).
    """
    home = Path(target).expanduser().resolve()
    # AIPOS-F312: 全新机器上 home 根目录尚未存在(官方接入向导 Step 1 先 git-init 再 project new, 后者才建目录)——
    # 一次性初始化命令此时应建出该目录再 git init, 而不是以 HOME_NOT_FOUND 拒绝首条命令;
    # 嵌套仓守卫(ALREADY_IN_GIT_REPO)按解析后的真实路径照常生效。
    if not home.exists():
        home.mkdir(parents=True, exist_ok=True)
    if is_git_repo(home):
        raise FileExistsError(f"HOME_ALREADY_GIT: home is already a git repo: {home}")
    ancestor = git_repo_ancestor(home)
    if ancestor is not None:
        raise FileExistsError(
            f"ALREADY_IN_GIT_REPO: {ancestor} — Lybra will not nest a git repo; "
            "commit/push via the existing repo (topology C)"
        )

    plan = plan_home_git_init(home, actor)
    (home / ".gitignore").write_text(plan["gitignore"], encoding="utf-8")

    ran: list[str] = []
    for cmd in plan["commands"]:
        proc = subprocess.run(cmd, cwd=str(home), capture_output=True, text=True)
        if proc.returncode != 0 and cmd[:2] == ["git", "init"]:
            # git < 2.28 不认 -b: 退回 git init + symbolic-ref, 结果同样是 main 分支
            subprocess.run(["git", "init"], cwd=str(home), check=True, capture_output=True, text=True)
            subprocess.run(["git", "symbolic-ref", "HEAD", f"refs/heads/{plan['commands'][0][-1]}"], cwd=str(home), check=True,
                           capture_output=True, text=True)
        elif proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, cmd, proc.stderr)
        ran.append(" ".join(cmd))

    return {"home": str(home), "ran": ran, "branch": plan["commands"][0][-1], "push_hint": list(plan["push_hint"])}
# AIPOS-316: Guard against direct invocation
from tools.aipos_cli._cli_entry_guard import check_direct_invocation
check_direct_invocation(__name__)
