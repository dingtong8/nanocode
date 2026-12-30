"""自进化的验证与回滚(受保护,Agent 不得修改)。

流程(负反馈闭环):
    本轮所有工具执行完 → git add -A 看有没有改动 → 有改动:
      路径检查(只允许 EVOLVABLE_PATHS)→ compileall → 通过则 commit,
      任何一步失败则 git reset --hard <本轮开始前的 HEAD> 并返回失败原因。

verify_node 在 graph.py 里调用 run_verify;结果写进 state["verify"],由 worker
翻译成 notice 事件;失败/成功说明也以 SystemMessage 回传给模型。
"""

import shutil
import subprocess
import sys
from pathlib import Path

from nanocode_core.safety import PROJECT_ROOT, check_changed_paths

COMPILE_TIMEOUT = 180  # compileall 超时(秒)
DETAIL_MAX = 800  # 回传给模型的失败输出截断长度(前 800 字符)
COMPILE_TARGETS = ["nanocode.py", "web_server.py", "nanocode_core"]


def _run(args: list[str], cwd: str, timeout: float = 60) -> tuple[int, str]:
    """跑一个子进程,合并 stdout/stderr 返回 (returncode, 输出);超时返回 -1。"""
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout or ""
    except subprocess.TimeoutExpired:
        return -1, f"timed out after {timeout}s"
    except OSError as err:
        return 127, f"{type(err).__name__}: {err}"


def _git(args: list[str], cwd: str, timeout: float = 60) -> tuple[int, str]:
    return _run(["git", *args], cwd, timeout=timeout)


def _python(args: list[str]) -> list[str]:
    """优先按项目约定用 uv run python;环境里没有 uv 时退回当前解释器。"""
    if shutil.which("uv"):
        return ["uv", "run", "python", *args]
    return [sys.executable, *args]


def git_head(cwd: str) -> str:
    """当前 git HEAD;不是 git 仓库或没有提交时返回空串。"""
    code, out = _git(["rev-parse", "HEAD"], cwd)
    return out.strip() if code == 0 else ""


def is_project_root(cwd: str) -> bool:
    try:
        return Path(cwd).resolve() == Path(PROJECT_ROOT).resolve()
    except OSError:
        return False


def _rollback(cwd: str, base_commit: str, reason: str, detail: str = "") -> dict:
    target = base_commit or "HEAD"
    code, out = _git(["reset", "--hard", target], cwd)
    if code != 0:
        detail = f"{detail}\nrollback failed: {out.strip()}" if detail else f"rollback failed: {out.strip()}"
    return {
        "status": "rolled_back",
        "base": target,
        "reason": reason,
        "detail": detail[:DETAIL_MAX],
    }


def _commit_message(changed: list[str]) -> str:
    label = ", ".join(changed[:3]) + ("..." if len(changed) > 3 else "")
    return f"evolve: update {label}"[:120]


def run_verify(base_commit: str, cwd: str) -> dict:
    """执行一次确认/提交或回滚,返回 verify 结果字典。

    status: clean(无改动) / committed(已提交) / rolled_back(已回滚) / skipped(非项目目录)
    """
    if not is_project_root(cwd):
        return {"status": "skipped"}

    code, out = _git(["add", "-A"], cwd)
    if code != 0:
        return {"status": "skipped", "detail": out.strip()[:DETAIL_MAX]}

    # 暂存区没有差异 = 工作区没有改动(git add -A 之后既含已跟踪修改也含新文件)
    code, _ = _git(["diff", "--cached", "--quiet"], cwd)
    if code == 0:
        return {"status": "clean"}

    code, out = _git(["diff", "--cached", "--name-only"], cwd)
    changed = [line.strip() for line in out.splitlines() if line.strip()]

    blocked = check_changed_paths(changed)
    if blocked:
        return _rollback(cwd, base_commit, blocked)

    code, out = _run(
        _python(["-m", "compileall", "-q", *COMPILE_TARGETS]),
        PROJECT_ROOT,
        timeout=COMPILE_TIMEOUT,
    )
    if code != 0:
        return _rollback(cwd, base_commit, "compileall failed", out.strip()[:DETAIL_MAX])

    message = _commit_message(changed)
    code, out = _git(["commit", "-m", message], cwd)
    if code != 0:
        return _rollback(cwd, base_commit, "git commit failed", out.strip()[:DETAIL_MAX])

    code, out = _git(["rev-parse", "--short", "HEAD"], cwd)
    return {
        "status": "committed",
        "commit": out.strip() if code == 0 else "",
        "message": message,
        "changed": changed,
    }


def feedback(result: dict) -> str:
    """把 verify 结果转成回传给模型的说明(SystemMessage);clean/skipped 返回空串。"""
    status = result.get("status")
    if status == "committed":
        files = ", ".join(result.get("changed") or [])
        commit = str(result.get("commit") or "")[:7]
        return (
            f"[verify] passed: changes committed as {commit} "
            f"({result.get('message') or ''}); files: {files}."
        )
    if status == "rolled_back":
        base = str(result.get("base") or "HEAD")[:7]
        lines = [
            f"[verify] FAILED: all changes of this round were rolled back to {base}.",
            f"reason: {result.get('reason') or 'unknown'}",
        ]
        detail = str(result.get("detail") or "").strip()
        if detail:
            lines.append(detail)
        return "\n".join(lines)
    return ""


def notice_text(result: dict) -> str:
    """给 Web UI 的 notice 文案。"""
    status = result.get("status")
    if status == "committed":
        files = ", ".join(result.get("changed") or [])
        commit = str(result.get("commit") or "")[:7]
        return f"已验证并提交 {commit}: {files}"
    if status == "rolled_back":
        return f"验证失败，已回滚: {result.get('reason') or 'unknown'}"
    return ""
