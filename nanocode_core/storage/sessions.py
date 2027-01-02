"""会话列表元数据(sessions 表)的读写:标题、时间、状态、会话级设置。"""

import sqlite3
import threading
import time

from nanocode_core.storage.db import (
    DEFAULT_APPROVAL,
    STATUS_IDLE,
    TITLE_MAX,
    _conn,
    checkpointer,
)

_lock = threading.Lock()
_COLUMNS = (
    "session_id, title, created_at, updated_at, status, approval_required, "
    "reasoning_effort, workspace, evolution, parent_session_id, fork_from_message_id"
)


def derive_title(message: str) -> str:
    """取首条用户消息的第一行作为标题,过长截断。"""
    text = " ".join(message.split())
    if len(text) <= TITLE_MAX:
        return text
    return text[:TITLE_MAX] + "…"


def touch_session(
    session_id: str,
    message: str | None = None,
    status: str | None = None,
    approval_required: bool | None = None,
) -> None:
    """创建会话记录或刷新其 updated_at。

    message 只在标题为空时用来生成标题(即首条消息);status 为 None 时保持不变。
    approval_required 只在新建时生效(None 用默认值),之后由 set_approval_required 改。
    """
    now = time.time()
    with _lock, _conn:
        row = _conn.execute(
            "SELECT title FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            title = derive_title(message) if message else ""
            _conn.execute(
                "INSERT INTO sessions "
                "(session_id, title, created_at, updated_at, status, approval_required) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    title,
                    now,
                    now,
                    status or STATUS_IDLE,
                    int(DEFAULT_APPROVAL if approval_required is None else approval_required),
                ),
            )
            return
        title = row["title"] or (derive_title(message) if message else "")
        if status is None:
            _conn.execute(
                "UPDATE sessions SET title = ?, updated_at = ? WHERE session_id = ?",
                (title, now, session_id),
            )
        else:
            _conn.execute(
                "UPDATE sessions SET title = ?, updated_at = ?, status = ? "
                "WHERE session_id = ?",
                (title, now, status, session_id),
            )


def set_approval_required(session_id: str, enabled: bool) -> None:
    """设置会话的人工审批开关(会话不存在时忽略)。"""
    _update(session_id, "approval_required", int(bool(enabled)))


def set_reasoning_effort(session_id: str, effort: str) -> None:
    """设置会话的思考强度(会话不存在时忽略)。"""
    _update(session_id, "reasoning_effort", effort)


def set_workspace(session_id: str, workspace: str) -> None:
    """设置会话的工作区(绝对路径;空串 = 用默认工作区)。会话不存在时忽略。"""
    _update(session_id, "workspace", workspace)


def set_evolution(session_id: str, enabled: bool) -> None:
    """设置会话的自进化模式开关。会话不存在时忽略。"""
    _update(session_id, "evolution", int(bool(enabled)))


def _update(session_id: str, column: str, value) -> None:
    with _lock, _conn:
        _conn.execute(
            f"UPDATE sessions SET {column} = ? WHERE session_id = ?", (value, session_id)
        )


def list_sessions(limit: int = 200) -> list[dict]:
    """按最近活动时间倒序列出会话。"""
    with _lock:
        rows = _conn.execute(
            f"SELECT {_COLUMNS} FROM sessions ORDER BY updated_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_session_dict(row) for row in rows]


def get_session(session_id: str) -> dict | None:
    with _lock:
        row = _conn.execute(
            f"SELECT {_COLUMNS} FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
    return _session_dict(row) if row else None


def _session_dict(row: sqlite3.Row) -> dict:
    """sessions 行转字典:approval_required / evolution 在库里是 0/1,对外给 bool。"""
    data = dict(row)
    data["approval_required"] = bool(data.get("approval_required"))
    data["evolution"] = bool(data.get("evolution"))
    return data


def create_fork_session(
    new_session_id: str,
    parent: dict,
    fork_from_message_id: str,
) -> dict:
    """为 fork 创建新会话记录:复制父会话设置,标题加 (分支) 后缀。"""
    now = time.time()
    base_title = str(parent.get("title") or "新会话").strip() or "新会话"
    title = base_title + " (分支)"
    if len(title) > TITLE_MAX:
        title = title[: TITLE_MAX - 1] + "…"
    with _lock, _conn:
        _conn.execute(
            "INSERT INTO sessions "
            "(session_id, title, created_at, updated_at, status, approval_required, "
            "reasoning_effort, workspace, evolution, parent_session_id, fork_from_message_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_session_id,
                title,
                now,
                now,
                STATUS_IDLE,
                int(bool(parent.get("approval_required"))),
                str(parent.get("reasoning_effort") or "high"),
                str(parent.get("workspace") or ""),
                int(bool(parent.get("evolution"))),
                str(parent.get("session_id") or ""),
                str(fork_from_message_id or ""),
            ),
        )
    return get_session(new_session_id) or {"session_id": new_session_id, "title": title}


def delete_session(session_id: str) -> bool:
    """删除会话元数据及其全部会话级状态(checkpoint / 文件快照 / 回滚审计)。

    快照与 rollback_log 以 session_id 归属;会话删除时一并清除,避免同一 session_id
    被复用后旧快照串入新会话的回滚预览。
    """
    existed = get_session(session_id) is not None
    with _lock, _conn:
        _conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        _conn.execute("DELETE FROM file_snapshots WHERE session_id = ?", (session_id,))
        _conn.execute("DELETE FROM rollback_log WHERE session_id = ?", (session_id,))
    try:
        checkpointer.delete_thread(session_id)
    except Exception:
        pass  # checkpointer 侧没有该 thread 时可能报错,忽略
    try:
        from nanocode_core.common import scratch

        scratch.cleanup_session(session_id)
    except Exception:
        pass  # 清理外部化输出失败不影响会话删除
    return existed
