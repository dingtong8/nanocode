"""文件类工具:read / grep / glob(只读)与 write / edit(写)。"""

import re
from pathlib import Path

from langchain.tools import tool

from nanocode_core.common.runtime import is_cancelled, workspace
from nanocode_core.common.scratch import resolve_scratch_path
from nanocode_core.common.text import bound_output, rel_path, should_ignore
from nanocode_core.safety import check_write_path, resolve_workspace_path
from nanocode_core.settings import CANCELLED_TOOL_RESULT, READ_DEFAULT_LINES


# ---------------------------------------------------------------- 只读
@tool
def read(path: str, offset: int = 1, limit: int = READ_DEFAULT_LINES) -> str:
    """Read a text file and return line-numbered content.

    Large files: use offset/limit to page through ranges instead of reading everything.
    Outputs above the offload threshold are externalized by the graph with a path that
    `read` can load again.

    Args:
        path: File path relative to cwd (or an externalized data/scratch output path)
        offset: 1-based line number to start from
        limit: Maximum number of lines to return (default 400)
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    target, error = resolve_workspace_path(path)
    if error:
        scratch_target = resolve_scratch_path(path)
        if not scratch_target:
            return f"error: {error}"
        target = scratch_target
    file = Path(target)
    if not file.exists():
        # 选定工作区不是项目根时,data/scratch/... 相对工作区不存在,回退到项目 scratch
        scratch_target = resolve_scratch_path(path)
        if scratch_target:
            target = scratch_target
            file = Path(target)
    try:
        lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return f"error: file not found: {path}"
    except IsADirectoryError:
        return f"error: {path} is a directory"

    offset = max(1, int(offset or 1))
    limit = max(1, int(limit or READ_DEFAULT_LINES))
    selected = lines[offset - 1 : offset - 1 + limit]
    if not selected:
        return f"(empty; file has {len(lines)} lines)" if lines else "(empty)"
    numbered = [f"{offset + i}: {line}" for i, line in enumerate(selected)]
    next_offset = offset - 1 + limit + 1
    if offset - 1 + limit < len(lines):
        numbered.append(
            f"... [{len(lines) - (offset - 1 + limit)} more lines; "
            f"total {len(lines)} lines; next offset={next_offset}; "
            "or pass a larger limit]"
        )
    return bound_output("\n".join(numbered))


@tool
def grep(pattern: str, path: str = ".", include: str = "*") -> str:
    """Search file contents with a regex pattern and return matching lines.

    Args:
        pattern: RE2/Python-compatible regular expression
        path: Directory or file to search in, relative to cwd
        include: Glob to filter file names, e.g. "*.py"
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    cwd = workspace()
    root_path, error = resolve_workspace_path(path, cwd)
    if error:
        return f"error: {error}"
    root = Path(root_path)
    if not root.exists():
        return f"error: path not found: {path}"

    try:
        regex = re.compile(pattern)
    except re.error as err:
        return f"error: invalid regex: {err}"

    if root.is_file():
        files = [root]
    else:
        files = []
        for f in root.rglob("*"):
            if not f.is_file() or not f.match(include):
                continue
            if should_ignore(Path(rel_path(f, cwd)).parts):
                continue
            # 防止经符号链接/特殊路径读到工作区外的文件
            if resolve_workspace_path(str(f), cwd)[1]:
                continue
            files.append(f)

    results = []
    for file in files:
        if is_cancelled():
            return CANCELLED_TOOL_RESULT
        try:
            for lineno, line in enumerate(
                file.read_text(encoding="utf-8", errors="replace").splitlines(), 1
            ):
                if regex.search(line):
                    results.append(f"{rel_path(file, cwd)}:{lineno}: {line.strip()}")
        except Exception:
            continue  # 跳过二进制/不可读文件

    if not results:
        return f"no matches for /{pattern}/"
    return bound_output("\n".join(results))


@tool
def glob(pattern: str, path: str = ".") -> str:
    """List file paths matching a glob pattern, sorted by modification time (newest first).

    Args:
        pattern: Glob pattern, e.g. "*.py" or "src/**/*.ts"
        path: Directory to search in, relative to cwd
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    cwd = workspace()
    root_path, error = resolve_workspace_path(path, cwd)
    if error:
        return f"error: {error}"
    root = Path(root_path)
    if not root.is_dir():
        return f"error: directory not found: {path}"
    pattern_path = Path(pattern)
    if pattern_path.is_absolute() or ".." in pattern_path.parts:
        return f"error: pattern must stay inside the workspace: {pattern}"
    try:
        candidates = list(root.glob(pattern))
    except (OSError, ValueError, NotImplementedError) as err:
        return f"error: invalid glob pattern: {err}"

    matches = []
    for f in candidates:
        if not f.is_file() or should_ignore(Path(rel_path(f, cwd)).parts):
            continue
        # 匹配结果若经符号链接指向工作区外则丢弃
        if resolve_workspace_path(str(f), cwd)[1]:
            continue
        matches.append(f)
    if not matches:
        return f"no files match {pattern}"

    matches.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return bound_output("\n".join(rel_path(f, cwd) for f in matches))


# ---------------------------------------------------------------- 写入
@tool
def write(path: str, content: str) -> str:
    """Write content to a file, creating parent directories and overwriting if it exists.

    Args:
        path: File path relative to cwd
        content: Full file content to write
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    target, blocked = check_write_path(path)
    if blocked:
        return f"error: {blocked}"
    try:
        file = Path(target)
        file.parent.mkdir(parents=True, exist_ok=True)
        if is_cancelled():
            return CANCELLED_TOOL_RESULT
        file.write_text(content, encoding="utf-8")
        return f"wrote {len(content)} chars to {path}"
    except Exception as err:
        return f"error: {err}"


@tool
def edit(path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
    """Replace an exact string in a file. `old_text` must match the file content exactly.

    Fails if `old_text` is not found, or matches multiple times (use replace_all to allow that).

    Args:
        path: File path relative to cwd
        old_text: Exact text to replace (must be unique unless replace_all=True)
        new_text: Replacement text
        replace_all: If True, replace every occurrence
    """
    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    target, blocked = check_write_path(path)
    if blocked:
        return f"error: {blocked}"
    try:
        file = Path(target)
        content = file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return f"error: file not found: {path}"
    except IsADirectoryError:
        return f"error: {path} is a directory"

    count = content.count(old_text)
    if count == 0:
        return f"error: old_text not found in {path}"
    if count > 1 and not replace_all:
        return f"error: old_text matches {count} times in {path}; make it unique or set replace_all=True"

    if is_cancelled():
        return CANCELLED_TOOL_RESULT
    updated = (
        content.replace(old_text, new_text)
        if replace_all
        else content.replace(old_text, new_text, 1)
    )
    file.write_text(updated, encoding="utf-8")
    replaced = count if replace_all else 1
    plural = "s" if replaced > 1 else ""
    return f"edited {path} ({replaced} replacement{plural})"
