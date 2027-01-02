"""工具输出外部化:大输出落盘到 data/scratch/<session>/<tool_call>.txt,历史只留摘要。

摘要按工具类型做结构化提取:
- grep/glob: 唯一路径列表(最多 GREP_SUMMARY_MAX_PATHS 条)+ 总匹配数
- bash: 开头片段 + 关键错误行 + 最后 BASH_SUMMARY_LAST_LINES 行
- 其他工具: 开头 TOOL_OUTPUT_PREVIEW_CHARS 字符
摘要始终包含行数/字符数/工具调用 ID/可读回的文件路径;失败时降级为有限截断并给出原因。
"""

import re

from nanocode_core.common import scratch
from nanocode_core.common.text import middle_truncate
from nanocode_core.settings import (
    BASH_SUMMARY_LAST_LINES,
    GREP_SUMMARY_MAX_PATHS,
    TOOL_OUTPUT_OFFLOAD_CHARS,
    TOOL_OUTPUT_PREVIEW_CHARS,
    TOOL_OUTPUT_SUMMARY_MAX_CHARS,
)

OFFLOAD_PREFIX = "[Output offloaded:"
COMPACT_PREFIX = "[Tool result compacted:"

_OFFLOAD_RE = re.compile(
    r"\[Output offloaded:\s*(\d+) lines,\s*(\d+) chars,\s*tool=([^,\s]+),"
    r"\s*call_id=([^,\s]+)\s*→\s*(\S+)\]"
)
_COMPACT_RE = re.compile(
    r"\[Tool result compacted:\s*tool=([^,\s]+),\s*call_id=([^,\s]+),\s*chars=(\d+)"
    r"(?:\s*→\s*(\S+))?\]"
)
_GREP_LINE_RE = re.compile(r"^(.+):\d+: ")
_ERROR_LINE_RE = re.compile(
    r"(?:^|\b)(?:error|failed|failure|traceback|exception|fatal|denied|"
    r"not found|segmentation fault|timed out|exit code)\b|错误|失败",
    re.IGNORECASE,
)


def parse_offload_stub(text: str) -> dict | None:
    """从外部化 stub 里解析原始行数/字符数/工具/调用 ID/路径;不是 stub 返回 None。"""
    match = _OFFLOAD_RE.search(str(text or ""))
    if not match:
        return None
    return {
        "lines": int(match.group(1)),
        "chars": int(match.group(2)),
        "tool": match.group(3),
        "call_id": match.group(4),
        "path": match.group(5),
    }


def parse_compact_stub(text: str) -> dict | None:
    match = _COMPACT_RE.search(str(text or ""))
    if not match:
        return None
    return {
        "tool": match.group(1),
        "call_id": match.group(2),
        "chars": int(match.group(3)),
        "path": match.group(4) or "",
    }


def _line_count(text: str) -> int:
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _cap(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 40:
        return text[:limit]
    marker = "\n... [summary truncated]"
    return text[: limit - len(marker)].rstrip() + marker


def _summary_grep_glob(text: str, tool_name: str, total_paths: int | None = None) -> str:
    raw_lines = [line.strip() for line in text.splitlines() if line.strip()]
    if tool_name == "grep":
        paths: list[str] = []
        seen: set[str] = set()
        for line in raw_lines:
            match = _GREP_LINE_RE.match(line)
            path = match.group(1) if match else line.split(":", 1)[0]
            if path not in seen:
                seen.add(path)
                paths.append(path)
        total = len(raw_lines)
        header = f"paths: unique={len(paths)} matches={total}"
    else:
        paths = []
        seen = set()
        for line in raw_lines:
            if line not in seen:
                seen.add(line)
                paths.append(line)
        total = len(raw_lines)
        header = f"paths: total={total}"
    listed = paths[:GREP_SUMMARY_MAX_PATHS]
    lines = [header]
    lines.extend(listed)
    if len(paths) > len(listed) or (tool_name == "grep" and total > len(listed)):
        lines.append(
            f"... [truncated: showing {len(listed)} of {len(paths)} paths"
            + (f" / {total} matches" if tool_name == "grep" else "")
            + "; use a more precise pattern or narrower path to narrow results]"
        )
    return "\n".join(lines)


def _clip_line(line: str, limit: int = 300) -> str:
    text = line.rstrip()
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _summary_bash(text: str) -> str:
    lines = text.splitlines()
    head = text[:TOOL_OUTPUT_PREVIEW_CHARS]
    error_lines: list[str] = []
    seen: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if not stripped or len(stripped) > 400 or stripped in seen:
            continue
        if _ERROR_LINE_RE.search(stripped):
            seen.add(stripped)
            error_lines.append(_clip_line(stripped))
            if len(error_lines) >= 8:
                break
    tail = [_clip_line(line) for line in lines[-BASH_SUMMARY_LAST_LINES:]]
    parts: list[str] = []
    if head.strip():
        parts.append("preview:\n" + head.rstrip())
    if error_lines:
        parts.append("key errors:\n" + "\n".join(error_lines))
    if tail:
        parts.append(f"last {len(tail)} lines:\n" + "\n".join(tail))
    return "\n".join(parts) if parts else "(empty output)"


def build_offload_stub(
    tool_name: str,
    text: str,
    path: str,
    tool_call_id: str,
    *,
    lines: int | None = None,
    chars: int | None = None,
    summary_budget: int | None = None,
) -> str:
    """构造外部化后的历史消息内容(摘要 + 行数/字符数 + 路径 + tool_call_id)。"""
    line_total = _line_count(text) if lines is None else lines
    char_total = len(text) if chars is None else chars
    header = (
        f"{OFFLOAD_PREFIX} {line_total} lines, {char_total} chars, "
        f"tool={tool_name or 'tool'}, call_id={tool_call_id or 'unknown'} → {path}]"
    )
    tool = str(tool_name or "")
    if tool in ("grep", "glob"):
        body = _summary_grep_glob(text, tool)
    elif tool == "bash":
        body = _summary_bash(text)
    else:
        preview = text[:TOOL_OUTPUT_PREVIEW_CHARS].rstrip()
        body = preview or "(empty output)"
        if tool == "read":
            body += f"\n[use read with offset/limit or the offloaded file for more; total {line_total} lines]"
    budget = TOOL_OUTPUT_SUMMARY_MAX_CHARS if summary_budget is None else max(0, summary_budget)
    body = _cap(body, budget)
    return header + ("\n" + body if body else "")


def maybe_offload(
    tool_name: str,
    result: str,
    *,
    session_id: str = "",
    tool_call_id: str = "",
    summary_budget: int | None = None,
) -> str:
    """若工具结果超过阈值则外部化;失败时降级为有限截断并附可读原因。"""
    text = str(result if result is not None else "")
    if len(text) <= TOOL_OUTPUT_OFFLOAD_CHARS:
        return text
    name = f"{tool_call_id or 'output'}.txt"
    try:
        path, _ = scratch.write_scratch(session_id or "local", name, text)
    except Exception as err:
        return (
            middle_truncate(text, TOOL_OUTPUT_OFFLOAD_CHARS)
            + f"\n[Output offload failed: {type(err).__name__}: {err}]"
        )
    return build_offload_stub(
        tool_name,
        text,
        path,
        tool_call_id,
        summary_budget=summary_budget,
    )


def compact_stub_line(
    tool_name: str, tool_call_id: str, chars: int, path: str = ""
) -> str:
    target = path or "not offloaded"
    return (
        f"{COMPACT_PREFIX} tool={tool_name or 'tool'}, "
        f"call_id={tool_call_id or 'unknown'}, chars={chars} → {target}]"
    )


def offload_for_compact(text: str, session_id: str, tool_call_id: str) -> tuple[int, str]:
    """微压缩时确保原始文本可恢复:返回 (原始字符数, 外部化路径或空串)。"""
    parsed = parse_offload_stub(text)
    if parsed is not None:
        return parsed["chars"], parsed["path"]
    if not session_id:
        return len(text), ""
    name = f"{tool_call_id or 'legacy'}.txt"
    path, _ = scratch.write_scratch(session_id, name, text)
    return len(text), path
