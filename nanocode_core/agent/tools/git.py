"""只读 git 工具:git_diff(给 Review 模式与普通排查查看未提交改动)。"""

import shutil
import subprocess
from pathlib import Path

from langchain.tools import tool

from nanocode_core.common.runtime import is_cancelled, workspace
from nanocode_core.common.text import bound_output
from nanocode_core.safety import resolve_workspace_path
from nanocode_core.settings import BASH_TIMEOUT, CANCELLED_TOOL_RESULT


@tool
def git_diff(staged: bool = False, path: str = "", context: int = 3) -> str:
    """Show uncommitted git diff (read-only, no file changes).

    Args:
        staged: Show staged changes (git diff --cached) when True
        path: Optional file or directory path relative to cwd to limit the diff
        context: Unified diff context lines (0-20, default 3)
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    git = shutil.which("git")
    if not git:
        return "error: git command not found"
    cwd = workspace()
    try:
        context = max(0, min(20, int(context)))
    except (TypeError, ValueError):
        context = 3
    args = [git, "--no-pager", "diff", "--no-color", f"--unified={context}"]
    if staged:
        args.append("--cached")
    if path:
        target, error = resolve_workspace_path(path, cwd)
        if error:
            return f"error: {error}"
        try:
            rel = Path(target).relative_to(Path(cwd).resolve()).as_posix()
        except ValueError:
            rel = path
        args.extend(["--", rel])
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=BASH_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return f"error: git diff timed out after {BASH_TIMEOUT}s"
    except OSError as err:
        return f"error: {err}"
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        if "not a git repository" in message.lower():
            return "error: not a git repository"
        return f"error: {message[:500] or f'git diff failed ({proc.returncode})'}"
    output = (proc.stdout or "").strip()
    if not output:
        return "(no uncommitted changes)"
    return bound_output(output)
