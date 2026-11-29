"""按钉死的提交做浅拉取，并复用已有缓存。"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

Runner = Callable[[Path, list[str], float], subprocess.CompletedProcess[str]]


class CheckoutError(RuntimeError):
    """缓存目录没能落到钉死的提交。"""


def fetch_argv(commit: str) -> list[str]:
    """浅拉取一个提交。深度固定为 1。"""
    return ["git", "fetch", "--depth", "1", "origin", commit]


def git_head(dest: Path, runner: Runner) -> str | None:
    """当前 HEAD；目录还不是仓库时返回 None。"""
    if not (dest / ".git").is_dir():
        return None
    proc = runner(dest, ["git", "rev-parse", "HEAD"], 30)
    if proc.returncode != 0:
        return None
    text = proc.stdout.strip()
    return text or None


def ensure_checkout(
    project: dict[str, Any],
    cache_root: Path,
    *,
    runner: Runner | None = None,
    timeout: float = 600,
) -> Path:
    """返回钉死提交的工作副本。HEAD 已匹配时不再 fetch。"""
    run = runner or default_runner
    dest = cache_root / str(project["id"])
    commit = str(project["commit"])
    if git_head(dest, run) == commit:
        return dest
    dest.mkdir(parents=True, exist_ok=True)
    if not (dest / ".git").is_dir():
        _check(run(dest, ["git", "init"], timeout), "git init")
        _check(
            run(
                dest, ["git", "remote", "add", "origin", str(project["repo"])], timeout
            ),
            "git remote add",
        )
    else:
        _ensure_origin(dest, str(project["repo"]), run, timeout)
    _check(run(dest, fetch_argv(commit), timeout), "git fetch")
    _check(
        run(dest, ["git", "checkout", "--force", "FETCH_HEAD"], timeout), "git checkout"
    )
    head = git_head(dest, run)
    if head != commit:
        raise CheckoutError(f"{project['id']}: HEAD {head} != {commit}")
    return dest


def default_runner(
    cwd: Path, argv: list[str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """执行一条 git 命令。"""
    try:
        return subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        return subprocess.CompletedProcess(argv, 124, stdout, stderr or "timeout")


def _ensure_origin(dest: Path, repo: str, run: Runner, timeout: float) -> None:
    current = run(dest, ["git", "remote", "get-url", "origin"], timeout)
    if current.returncode != 0:
        _check(
            run(dest, ["git", "remote", "add", "origin", repo], timeout),
            "git remote add",
        )
        return
    if current.stdout.strip() != repo:
        _check(
            run(dest, ["git", "remote", "set-url", "origin", repo], timeout),
            "git remote set-url",
        )


def _check(proc: subprocess.CompletedProcess[str], label: str) -> None:
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise CheckoutError(f"{label} failed: {detail}")
