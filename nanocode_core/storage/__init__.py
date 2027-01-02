"""SQLite 持久化层:LangGraph checkpoint + 会话列表元数据。

  db.py          连接、表结构、常量、checkpoint 清理与空间回收(checkpointer 也在这里)
  sessions.py    sessions 表的读写(会话列表、标题、会话级设置)

本文件只做统一出口:外部用 `from nanocode_core import storage` 然后 storage.xxx 即可,
这里只导出外部真正用到的符号。
"""

from nanocode_core.storage.db import (
    DEFAULT_APPROVAL,
    DEFAULT_REASONING_EFFORT,
    STATUS_IDLE,
    STATUS_RUNNING,
    STATUS_STOPPED,
    checkpointer,
    has_thread,
    prune_checkpoints,
)
from nanocode_core.storage.sessions import (
    create_fork_session,
    delete_session,
    get_session,
    list_sessions,
    set_approval_required,
    set_evolution,
    set_reasoning_effort,
    set_workspace,
    touch_session,
)

__all__ = [
    "DEFAULT_APPROVAL",
    "DEFAULT_REASONING_EFFORT",
    "STATUS_IDLE",
    "STATUS_RUNNING",
    "STATUS_STOPPED",
    "checkpointer",
    "create_fork_session",
    "delete_session",
    "get_session",
    "has_thread",
    "list_sessions",
    "prune_checkpoints",
    "set_approval_required",
    "set_evolution",
    "set_reasoning_effort",
    "set_workspace",
    "touch_session",
]
