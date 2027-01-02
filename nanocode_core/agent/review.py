"""Review 模式辅助:解析 /review 命令、检查 git diff 是否可审查。"""

import shutil
import subprocess

from nanocode_core.settings import BASH_TIMEOUT

REVIEW_PROMPT = (
    "\n\n## Review mode (read-only)\n"
    "You are reviewing the current uncommitted git diff in READ-ONLY mode.\n"
    "- Use git_diff to inspect the diff and read/grep/glob/load_skill to inspect "
    "surrounding code. write/edit/bash/job/subagent/MCP tools are disabled.\n"
    "- Never modify files or run mutating commands.\n"
    "- Output structured Markdown grouped by file with line numbers. For each issue use:\n"
    "  - `[blocker|warning|nit] path:line — problem`\n"
    "    - Reason: ...\n"
    "    - Suggestion: ...\n"
    "- Cover correctness, security, performance, boundary conditions and tests.\n"
    "- If no issues are found, explicitly state: 未发现问题。\n"
    "- If the user message after `/review` gives a focus, prioritize it."
)


def parse_review_command(message: str) -> tuple[bool, str]:
    """判断消息是否为 /review 斜杠命令,返回 (是否 review, 重点提示)。"""
    text = (message or "").strip()
    if text == "/review":
        return True, ""
    if text.startswith("/review "):
        return True, text[len("/review") :].strip()
    return False, ""


def precheck(cwd: str) -> tuple[bool, str]:
    """检查当前工作区能否审查;返回 (可审查, 不可审查时的清晰提示)。"""
    git = shutil.which("git")
    if not git:
        return False, "未找到 git 命令，无法读取未提交的 diff。"
    try:
        rev = subprocess.run(
            [git, "rev-parse", "--is-inside-work-tree"],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=BASH_TIMEOUT,
        )
        if rev.returncode != 0 or rev.stdout.strip() != "true":
            return False, "当前工作区不是 git 仓库，无法进行 diff 审查。"
        unstaged = subprocess.run(
            [git, "--no-pager", "diff", "--quiet"],
            cwd=cwd,
            timeout=BASH_TIMEOUT,
        )
        staged = subprocess.run(
            [git, "--no-pager", "diff", "--quiet", "--cached"],
            cwd=cwd,
            timeout=BASH_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        return False, f"检查 git 状态失败: {err}"
    if unstaged.returncode not in (0, 1) or staged.returncode not in (0, 1):
        return False, "读取 git 状态失败，请检查工作区是否正常。"
    if unstaged.returncode == 0 and staged.returncode == 0:
        return False, "当前工作区没有未提交改动可供审查。"
    return True, ""
