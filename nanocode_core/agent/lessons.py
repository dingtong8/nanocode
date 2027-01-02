"""项目级失败反思记忆(受保护,Agent 不得修改):读写 data/lessons.md。

自进化验证失败并回滚后,verify_node 调 record_failure 追加一条原因;构造 system
prompt 时由 build_lessons_prompt 只读注入最近若干条(独立 `## Project Lessons`
小节,总大小 ≤ 4 KiB,超出截断并提示),避免跨会话重复犯错。
文件只保留最近 MAX_ENTRIES 条;文件不存在/为空时不注入。
"""

import os
import re
import time

from nanocode_core.config import DATA_DIR

LESSONS_PATH = os.path.join(DATA_DIR, "lessons.md")
MAX_ENTRIES = 100  # 文件最多保留条数(避免无限增长)
RECENT_ENTRIES = 10  # 注入提示词的最近条数
MAX_PROMPT_BYTES = 4 * 1024  # 注入片段(含标题)的总字节上限
LESSONS_HEADER = (
    "## Project Lessons\n"
    "Project-level pitfalls recorded from earlier failed runs. "
    "Treat these as established constraints and avoid repeating them:\n\n"
)
TRUNCATED_SUFFIX = "\n... [lessons truncated]"


def _read_entries() -> list[str]:
    """读出所有条目(每条是不带 '## ' 前缀的正文块)。"""
    try:
        with open(LESSONS_PATH, encoding="utf-8") as file:
            text = file.read()
    except OSError:
        return []
    blocks = re.split(r"(?m)^## ", text.strip())
    return [block.strip() for block in blocks if block.strip()]


def _write_entries(entries: list[str]) -> None:
    os.makedirs(os.path.dirname(LESSONS_PATH) or ".", exist_ok=True)
    kept = entries[-MAX_ENTRIES:]
    body = "\n\n".join(f"## {entry}" for entry in kept)
    with open(LESSONS_PATH, "w", encoding="utf-8") as file:
        file.write(body + ("\n" if body else ""))


def _one_line(text: str, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def append_lesson(
    reason: str, changed: list[str] | None = None, detail: str = ""
) -> None:
    """追加一条失败教训(UTF-8),并在超过 MAX_ENTRIES 时裁剪最旧的条目。"""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    lines = [stamp, f"reason: {_one_line(reason, 200) or 'unknown'}"]
    files = ", ".join(changed or [])
    if files:
        lines.append(f"files: {_one_line(files, 300)}")
    if detail:
        lines.append(f"detail: {_one_line(detail, 300)}")
    entries = _read_entries()
    entries.append("\n".join(lines))
    try:
        _write_entries(entries)
    except OSError:
        pass  # 写教训失败不影响主流程


def record_failure(result: dict) -> None:
    """把一次 verify 回滚结果记成教训(verify_node 调用)。"""
    append_lesson(
        str(result.get("reason") or "verify failed"),
        list(result.get("changed") or []),
        str(result.get("detail") or ""),
    )


def build_lessons_prompt() -> str:
    """构造注入 system prompt 的 Project Lessons 片段;没有记录/为空时返回空串。

    只读 data/lessons.md;整个区块(含标题)不超过 MAX_PROMPT_BYTES 字节,
    超出时截断并附 `[lessons truncated]` 提示。
    """
    entries = _read_entries()[-RECENT_ENTRIES:]
    if not entries:
        return ""
    body = "\n\n".join(entries).strip()
    if not body:
        return ""
    budget = MAX_PROMPT_BYTES - len(LESSONS_HEADER.encode("utf-8"))
    raw = body.encode("utf-8", errors="replace")
    if len(raw) > budget:
        suffix = TRUNCATED_SUFFIX.encode("utf-8")
        if budget <= len(suffix):
            body = raw[:budget].decode("utf-8", errors="ignore")
        else:
            head = raw[: budget - len(suffix)].decode("utf-8", errors="ignore")
            body = head + TRUNCATED_SUFFIX
    return LESSONS_HEADER + body
