"""SQLite 连接、表结构与 checkpoint 维护。

数据文件默认 `<项目根目录>/data/nanocode.db`(`NANOCODE_DB` 可覆盖)。所有生成的数据
(会话库、配置)都放在项目根目录的 data/ 下,不写到用户目录或项目目录之外。

checkpointer 与 sessions 表各用一个连接:SqliteSaver 在内部对连接加了锁,分开连接
可以避免长事务互相阻塞;WAL 模式保证读写并发。

为什么还要清理 checkpoint:LangGraph 每走一步(superstep)就把**整份状态**写成一个新的
checkpoint 行,历史越长、步数越多占用是平方级增长(实测一个 1600 条消息的会话存了两千
多份快照,光它自己就占 3GB)。我们只用「最新状态」和「最新待恢复的挂起点」,所以每个
会话只保留最近 KEEP_CHECKPOINTS 个。
"""

import os
import sqlite3
import threading

from langgraph.checkpoint.sqlite import SqliteSaver

from nanocode_core import config

DATA_DIR = config.DATA_DIR
DB_PATH = (os.environ.get("NANOCODE_DB") or "").strip() or os.path.join(
    DATA_DIR, "nanocode.db"
)

TITLE_MAX = 60  # 列表里标题的最大字符数
KEEP_CHECKPOINTS = 10  # 每个会话保留多少个 checkpoint(见 prune_checkpoints)

# 会话状态: idle=空闲(已回复完) / running=后台运行中 / stopped=有挂起任务可恢复
STATUS_IDLE = "idle"
STATUS_STOPPED = "stopped"
STATUS_RUNNING = "running"

DEFAULT_APPROVAL = False  # 人工审批开关默认关闭
DEFAULT_REASONING_EFFORT = "high"  # 思考强度默认值(与 DeepSeek 的默认一致)

os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
if os.path.dirname(DB_PATH) == DATA_DIR:
    try:
        os.chmod(DATA_DIR, 0o700)  # 里面是完整会话历史与密钥,只给当前用户
    except OSError:
        pass


def connect(row_factory=None) -> sqlite3.Connection:
    """打开一个允许跨线程使用的连接,并启用 WAL 与忙等超时。"""
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    if row_factory is not None:
        conn.row_factory = row_factory
    return conn


# SqliteSaver 自己会锁连接,这里不再设 row_factory,避免影响它的内部取值方式
_ckpt_conn = connect()
checkpointer = SqliteSaver(_ckpt_conn)
checkpointer.setup()  # 幂等:首次运行建 checkpoints/writes/blobs 表

_conn = connect(row_factory=sqlite3.Row)
_conn.execute(
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        title      TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        status     TEXT NOT NULL DEFAULT 'idle',
        approval_required INTEGER NOT NULL DEFAULT 0,
        reasoning_effort TEXT NOT NULL DEFAULT 'high',
        workspace  TEXT NOT NULL DEFAULT '',
        evolution  INTEGER NOT NULL DEFAULT 0,
        parent_session_id TEXT NOT NULL DEFAULT '',
        fork_from_message_id TEXT NOT NULL DEFAULT ''
    )
    """
)
# 旧库迁移:进化开关 / 会话 fork 关联字段
_session_columns = {
    row["name"] for row in _conn.execute("PRAGMA table_info(sessions)").fetchall()
}
for _column, _ddl in (
    ("evolution", "ALTER TABLE sessions ADD COLUMN evolution INTEGER NOT NULL DEFAULT 0"),
    (
        "parent_session_id",
        "ALTER TABLE sessions ADD COLUMN parent_session_id TEXT NOT NULL DEFAULT ''",
    ),
    (
        "fork_from_message_id",
        "ALTER TABLE sessions ADD COLUMN fork_from_message_id TEXT NOT NULL DEFAULT ''",
    ),
):
    if _column not in _session_columns:
        _conn.execute(_ddl)
_conn.execute(
    "CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions (updated_at DESC)"
)
# 每轮 write/edit 的文件前后快照(用于按助手消息一键回滚;不依赖 git)
_conn.execute(
    """
    CREATE TABLE IF NOT EXISTS file_snapshots (
        session_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        path TEXT NOT NULL,
        workspace TEXT NOT NULL,
        before_content TEXT,
        after_content TEXT,
        existed INTEGER NOT NULL DEFAULT 0,
        skipped INTEGER NOT NULL DEFAULT 0,
        skip_reason TEXT NOT NULL DEFAULT '',
        undone INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        undone_at REAL,
        PRIMARY KEY (session_id, message_id, path)
    )
    """
)
_conn.execute(
    "CREATE INDEX IF NOT EXISTS idx_file_snapshots_session ON file_snapshots (session_id)"
)
_conn.execute(
    """
    CREATE TABLE IF NOT EXISTS rollback_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        created_at REAL NOT NULL,
        ok INTEGER NOT NULL DEFAULT 0,
        detail TEXT NOT NULL DEFAULT ''
    )
    """
)
# 每次 LLM 调用的 token 用量与估算费用(统计页面数据源;created_at 为北京时间 ISO 字符串;
# status: complete=收到 API usage / incomplete=中止断流只拿到部分 / unknown=响应缺 usage;
# call_type: chat/title/input_completion/compact/subagent/review/verify/other;
# reasoning_tokens 为 API 报告的思考 Token 明细,completion_tokens 为已含思考的计费输出)
_conn.execute(
    """
    CREATE TABLE IF NOT EXISTS token_usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        model TEXT NOT NULL DEFAULT '',
        prompt_tokens INTEGER NOT NULL DEFAULT 0,
        completion_tokens INTEGER NOT NULL DEFAULT 0,
        cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
        cache_miss_tokens INTEGER NOT NULL DEFAULT 0,
        reasoning_tokens INTEGER NOT NULL DEFAULT 0,
        cost REAL NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'complete',
        call_type TEXT NOT NULL DEFAULT 'other'
    )
    """
)
# 旧库迁移:usage 完整性状态 / 思考 Token / 调用来源分类字段
_usage_columns = {
    row["name"] for row in _conn.execute("PRAGMA table_info(token_usage)").fetchall()
}
if "status" not in _usage_columns:
    _conn.execute(
        "ALTER TABLE token_usage ADD COLUMN status TEXT NOT NULL DEFAULT 'complete'"
    )
if "reasoning_tokens" not in _usage_columns:
    _conn.execute(
        "ALTER TABLE token_usage ADD COLUMN reasoning_tokens INTEGER NOT NULL DEFAULT 0"
    )
if "call_type" not in _usage_columns:
    _conn.execute(
        "ALTER TABLE token_usage ADD COLUMN call_type TEXT NOT NULL DEFAULT 'other'"
    )
    # 旧数据按既有约定回填:session_id 为空的是输入补全,其余为聊天调用
    _conn.execute(
        "UPDATE token_usage SET call_type = "
        "CASE WHEN session_id = '' THEN 'input_completion' ELSE 'chat' END "
        "WHERE call_type = 'other'"
    )
_conn.execute(
    "CREATE INDEX IF NOT EXISTS idx_token_usage_created_at ON token_usage (created_at)"
)
_conn.execute(
    "CREATE INDEX IF NOT EXISTS idx_token_usage_session ON token_usage (session_id)"
)
_conn.execute(
    "CREATE INDEX IF NOT EXISTS idx_token_usage_session_created "
    "ON token_usage (session_id, created_at)"
)
# 进程启动时不存在任何运行中的 worker;上次异常退出遗留的 running 标记改为 stopped,
# 由 checkpoint 的挂起任务状态决定是否真正可恢复。
_conn.execute(
    "UPDATE sessions SET status = ? WHERE status = ?",
    (STATUS_STOPPED, STATUS_RUNNING),
)
_conn.commit()


_lock = threading.Lock()


def _prune_thread(conn: sqlite3.Connection, thread: str, ns: str, keep: int) -> int:
    """清理单个 thread 的旧 checkpoint,返回删除的 checkpoint 行数。

    除了最近 keep 个,还要保留带 `__interrupt__` 写入的 checkpoint:人工审批/暂停
    挂起点可能早于最近 keep 个快照,误删会让 /api/resume 或审批恢复失效。
    """
    kept = [
        r["checkpoint_id"]
        for r in conn.execute(
            "SELECT checkpoint_id FROM checkpoints "
            "WHERE thread_id = ? AND checkpoint_ns = ? "
            "ORDER BY checkpoint_id DESC LIMIT ?",
            (thread, ns, keep),
        ).fetchall()
    ]
    if not kept:
        return 0
    newest = kept[-1]
    interrupt_ids = [
        r["checkpoint_id"]
        for r in conn.execute(
            "SELECT DISTINCT checkpoint_id FROM writes "
            "WHERE thread_id = ? AND checkpoint_ns = ? AND channel = '__interrupt__' "
            "AND checkpoint_id < ?",
            (thread, ns, newest),
        ).fetchall()
    ]
    with conn:
        if interrupt_ids:
            marks = ",".join("?" for _ in interrupt_ids)
            params = [thread, ns, newest, *interrupt_ids]
            cur = conn.execute(
                "DELETE FROM checkpoints WHERE thread_id = ? AND checkpoint_ns = ? "
                f"AND checkpoint_id < ? AND checkpoint_id NOT IN ({marks})",
                params,
            )
            conn.execute(
                "DELETE FROM writes WHERE thread_id = ? AND checkpoint_ns = ? "
                f"AND checkpoint_id < ? AND checkpoint_id NOT IN ({marks})",
                params,
            )
        else:
            cur = conn.execute(
                "DELETE FROM checkpoints WHERE thread_id = ? AND checkpoint_ns = ? "
                "AND checkpoint_id < ?",
                (thread, ns, newest),
            )
            conn.execute(
                "DELETE FROM writes WHERE thread_id = ? AND checkpoint_ns = ? "
                "AND checkpoint_id < ?",
                (thread, ns, newest),
            )
    return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


def prune_checkpoints(session_id: str | None = None, keep: int = KEEP_CHECKPOINTS) -> int:
    """删掉每个会话较早的 checkpoint(连同它们的 writes),返回删除的行数。

    session_id 为 None 时处理所有会话(启动时做一次);writes 里指向已删 checkpoint 的
    行也一并清掉,不然那张表会留下孤儿记录。带 `__interrupt__` 的挂起点始终保留。
    """
    keep = max(1, keep)
    deleted = 0
    with _lock:
        rows = _conn.execute(
            "SELECT thread_id, checkpoint_ns FROM checkpoints "
            "GROUP BY thread_id, checkpoint_ns"
        ).fetchall()
        for row in rows:
            thread, ns = row["thread_id"], row["checkpoint_ns"]
            if session_id is not None and thread != session_id:
                continue
            deleted += _prune_thread(_conn, thread, ns, keep)
    return deleted


def auto_vacuum_if_new() -> None:
    """打开 auto_vacuum=INCREMENTAL,让删数据后能直接回收空间(要 VACUUM 才生效)。"""
    try:
        with _lock:
            pages = _conn.execute("PRAGMA page_count").fetchone()[0]
            if pages == 0:
                _conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
                _conn.execute("VACUUM")
            elif _conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0:
                _conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
    except Exception:
        pass  # 只是优化,失败不影响功能


def reclaim_space(threshold_mb: float = 32.0) -> int:
    """空闲页超过阈值时 VACUUM 把空间还给文件系统(返回整理前的空闲 MB 数)。

    删数据只是把页标成空闲,文件不会变小;VACUUM 需要独占锁和额外一倍磁盘空间,
    所以只在启动时、且空闲页很多时才做。
    """
    try:
        with _lock:
            free = _conn.execute("PRAGMA freelist_count").fetchone()[0]
            size = _conn.execute("PRAGMA page_size").fetchone()[0]
            free_mb = free * size / 1e6
            if free_mb < threshold_mb:
                return 0
            _conn.execute("VACUUM")
            try:
                _conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
            return int(free_mb)
    except Exception:
        return 0


def startup_housekeeping() -> None:
    """启动时清理各会话多余的 checkpoint,并把空出来的空间还给文件系统。"""
    try:
        auto_vacuum_if_new()
        prune_checkpoints()
        reclaim_space()
    except Exception:
        pass  # 整理失败不该拖垮启动


def has_thread(session_id: str) -> bool:
    """该 session 是否在 checkpoint 中留有状态(用于重启后判断能否恢复/续聊)。"""
    try:
        return checkpointer.get_tuple({"configurable": {"thread_id": session_id}}) is not None
    except Exception:
        return False


startup_housekeeping()
