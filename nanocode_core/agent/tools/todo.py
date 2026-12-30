"""todo 工具:维护会话任务清单,帮模型规划多步工作(保留自旧版 nanocode)。"""

from langchain.tools import tool

TODO_STATUSES = ("pending", "in_progress", "completed")


def normalize_todos(raw) -> list[dict[str, str]]:
    """校验并规范化 todo 列表。"""
    if not isinstance(raw, list):
        raise ValueError("todos must be a list")
    todos: list[dict[str, str]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"todo #{index} must be an object")
        content = item.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"todo #{index} needs non-empty content")
        status = item.get("status", "pending")
        if status not in TODO_STATUSES:
            raise ValueError(
                f"todo #{index} has invalid status {status!r}; "
                f"status must be one of {', '.join(TODO_STATUSES)}"
            )
        todos.append({"content": content.strip(), "status": status})
    return todos


def format_todos(todos: list[dict[str, str]]) -> str:
    if not todos:
        return "Todo list cleared (no tasks)."
    marks = {"pending": "[ ]", "in_progress": "[~]", "completed": "[x]"}
    lines = [f"{marks[item['status']]} {item['content']}" for item in todos]
    done = sum(1 for item in todos if item["status"] == "completed")
    lines.append(f"({done}/{len(todos)} completed)")
    return "\n".join(lines)


@tool
def todo(todos: list[dict[str, str]]) -> str:
    """Update the session task list; pass the full list of todos.

    Args:
        todos: Full replacement task list; each item is
            {"content": str, "status": "pending" | "in_progress" | "completed"}
    """
    try:
        normalized = normalize_todos(todos)
    except ValueError as err:
        # 明确的错误信息直接返回给模型(而不是抛异常),便于它自我修正后重试
        return f"error: invalid todo list: {err}"
    return format_todos(normalized)


# evolved-p2-ok
# evolved-p3
# test-evolve
