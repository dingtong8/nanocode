"""按助手消息记录写/改文件的前后快照,支持冲突检测与一键回滚(不依赖 git)。

- graph.tool_node 在执行 write/edit 前调用 begin_record,成功后 finish_record;
- 快照存在现有 SQLite 数据库(data/nanocode.db)的 file_snapshots 表;
- rollback 只恢复仍与当轮 after_content 匹配的文件;后续被改过的文件标记 conflict,
  默认跳过(force=True 才强制覆盖),绝不执行 git reset --hard;
- 回滚操作写入 rollback_log 审计,快照内容保留(标记 undone)便于追溯;
- 回滚结果通过 SystemMessage 注入会话 checkpoint(通知模型)。
"""

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from nanocode_core import safety
from nanocode_core.common.runtime import workspace
from nanocode_core.settings import SNAPSHOT_MAX_FILE_BYTES
from nanocode_core.storage import db as storage_db

_lock = threading.Lock()
TOOL_NAMES = ("write", "edit")


@dataclass
class PendingRecord:
    session_id: str
    message_id: str
    path: str
    workspace: str
    target: Path
    before_content: str | None
    existed: bool
    skipped_reason: str = ""


def _read_text(path: Path) -> tuple[str | None, str]:
    """读取文本用于快照;过大/二进制/非 UTF-8 返回 (None, 跳过原因)。"""
    if not path.exists():
        return None, ""
    if not path.is_file():
        return None, "not a regular file"
    try:
        size = path.stat().st_size
        if size > SNAPSHOT_MAX_FILE_BYTES:
            return None, f"file too large to snapshot ({size} bytes)"
        raw = path.read_bytes()
    except OSError as err:
        return None, f"cannot read file: {err}"
    if b"\x00" in raw[:4096]:
        return None, "binary file"
    try:
        return raw.decode("utf-8"), ""
    except UnicodeDecodeError:
        return None, "non-utf8 file"


def _resolve_rel(path: str, ws: str) -> tuple[str, Path, str]:
    target, error = safety.resolve_workspace_path(path, ws)
    if error:
        return "", Path(), error
    try:
        rel = Path(target).resolve().relative_to(Path(ws).resolve()).as_posix()
    except (OSError, ValueError):
        return "", Path(), f"path is outside the workspace: {path}"
    return rel, Path(target), ""


def begin_record(
    session_id: str, message_id: str, tool_name: str, args: dict
) -> PendingRecord | None:
    """在 write/edit 执行前读取文件原内容;无法记录时返回 None(不影响工具执行)。"""
    try:
        if not session_id or not message_id or tool_name not in TOOL_NAMES:
            return None
        if not isinstance(args, dict):
            return None
        raw_path = args.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None
        ws = str(Path(workspace()).resolve())
        rel, target, error = _resolve_rel(raw_path, ws)
        if error:
            return None
        existed = target.exists()
        before, reason = _read_text(target)
        return PendingRecord(
            session_id=session_id,
            message_id=message_id,
            path=rel,
            workspace=ws,
            target=target,
            before_content=before,
            existed=existed,
            skipped_reason=reason,
        )
    except Exception:
        return None


def finish_record(pending: PendingRecord | None, observation: str) -> None:
    """write/edit 成功后记录 after_content(同一消息多次写同一路径保留最初 before)。"""
    if pending is None or str(observation).startswith("error:"):
        return
    try:
        after, after_reason = _read_text(pending.target)
        skipped = bool(pending.skipped_reason or after_reason)
        skip_reason = pending.skipped_reason or after_reason
        now = time.time()
        with _lock, storage_db._conn:
            row = storage_db._conn.execute(
                "SELECT session_id FROM file_snapshots "
                "WHERE session_id = ? AND message_id = ? AND path = ?",
                (pending.session_id, pending.message_id, pending.path),
            ).fetchone()
            if row is None:
                storage_db._conn.execute(
                    "INSERT INTO file_snapshots "
                    "(session_id, message_id, path, workspace, before_content, after_content, "
                    "existed, skipped, skip_reason, undone, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                    (
                        pending.session_id,
                        pending.message_id,
                        pending.path,
                        pending.workspace,
                        pending.before_content,
                        after,
                        int(pending.existed),
                        int(skipped),
                        skip_reason,
                        now,
                    ),
                )
            else:
                storage_db._conn.execute(
                    "UPDATE file_snapshots SET after_content = ?, skipped = ?, skip_reason = ? "
                    "WHERE session_id = ? AND message_id = ? AND path = ?",
                    (
                        after,
                        int(skipped),
                        skip_reason,
                        pending.session_id,
                        pending.message_id,
                        pending.path,
                    ),
                )
    except Exception:
        pass  # 快照失败不影响工具结果


def turn_snapshots(session_id: str) -> dict[str, list[str]]:
    """{message_id: [file paths]} 仅包含尚未回滚的快照。"""
    with _lock:
        rows = storage_db._conn.execute(
            "SELECT message_id, path FROM file_snapshots "
            "WHERE session_id = ? AND undone = 0 ORDER BY created_at, path",
            (session_id,),
        ).fetchall()
    result: dict[str, list[str]] = {}
    for row in rows:
        result.setdefault(row["message_id"], []).append(row["path"])
    return result


def attach_to_turns(turns: list[dict], session_id: str) -> list[dict]:
    """给助手回合附上 rollback_files 列表(供前端显示「回滚此轮修改」按钮)。"""
    mapping = turn_snapshots(session_id)
    if not mapping:
        return turns
    for turn in turns:
        if turn.get("role") != "assistant":
            continue
        message_id = str(turn.get("id") or "")
        files = mapping.get(message_id)
        if files:
            turn["rollback_files"] = files
    return turns


def _current_status(row) -> tuple[str, str]:
    if row["skipped"]:
        return "skipped", row["skip_reason"] or "snapshot skipped"
    ws = row["workspace"]
    target, error = safety.resolve_workspace_path(row["path"], ws)
    if error:
        return "error", error
    current, reason = _read_text(Path(target))
    if reason and current is None and Path(target).exists():
        return "conflict", f"无法读取当前文件: {reason}"
    after = row["after_content"]
    before = row["before_content"]
    if current == after:
        return "clean", ""
    if current == before:
        return "already_restored", ""
    return "conflict", "文件在该轮之后被修改"


def _rows(session_id: str, message_id: str) -> list:
    with _lock:
        return storage_db._conn.execute(
            "SELECT * FROM file_snapshots "
            "WHERE session_id = ? AND message_id = ? AND undone = 0 ORDER BY path",
            (session_id, message_id),
        ).fetchall()


def preview(session_id: str, message_id: str) -> dict:
    """预览某条助手消息的可回滚文件与冲突状态。"""
    rows = _rows(session_id, message_id)
    files = []
    conflicts = []
    for row in rows:
        status, reason = _current_status(row)
        files.append({"path": row["path"], "status": status, "reason": reason})
        if status == "conflict":
            conflicts.append(row["path"])
    return {
        "ok": True,
        "session_id": session_id,
        "message_id": message_id,
        "files": files,
        "conflicts": conflicts,
        "has_conflicts": bool(conflicts),
        "restorable": [item["path"] for item in files if item["status"] == "clean"],
    }


def _restore_file(row) -> tuple[bool, str]:
    ws = row["workspace"]
    target, error = safety.resolve_workspace_path(row["path"], ws)
    if error:
        return False, error
    file = Path(target)
    try:
        if row["before_content"] is None:
            if file.exists():
                if file.is_dir():
                    return False, "target is a directory"
                file.unlink()
            return True, "removed (did not exist before this turn)"
        file.parent.mkdir(parents=True, exist_ok=True)
        # 用字节写回,避免 Windows 文本模式把已有 \r\n 再翻译成 \r\r\n
        file.write_bytes(row["before_content"].encode("utf-8"))
        return True, "restored"
    except OSError as err:
        return False, f"write failed: {err}"


def rollback(session_id: str, message_id: str, force: bool = False) -> dict:
    """执行回滚:默认只恢复干净文件,冲突文件需 force=True 才覆盖;写入审计日志。"""
    rows = _rows(session_id, message_id)
    if not rows:
        return {"ok": False, "error": "没有可回滚的文件记录"}
    restored: list[str] = []
    skipped: list[dict] = []
    failed: list[dict] = []
    conflicts: list[str] = []
    now = time.time()
    for row in rows:
        status, reason = _current_status(row)
        if status == "conflict":
            conflicts.append(row["path"])
            if not force:
                skipped.append({"path": row["path"], "reason": reason})
                continue
        elif status == "skipped":
            skipped.append({"path": row["path"], "reason": reason})
            continue
        elif status == "error":
            failed.append({"path": row["path"], "reason": reason})
            continue
        ok, detail = _restore_file(row)
        if not ok:
            failed.append({"path": row["path"], "reason": detail})
            continue
        restored.append(row["path"])
        with _lock, storage_db._conn:
            storage_db._conn.execute(
                "UPDATE file_snapshots SET undone = 1, undone_at = ? "
                "WHERE session_id = ? AND message_id = ? AND path = ?",
                (now, session_id, message_id, row["path"]),
            )
    detail = {
        "message_id": message_id,
        "force": bool(force),
        "restored": restored,
        "skipped": skipped,
        "failed": failed,
        "conflicts": conflicts,
    }
    try:
        with _lock, storage_db._conn:
            storage_db._conn.execute(
                "INSERT INTO rollback_log (session_id, message_id, created_at, ok, detail) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    session_id,
                    message_id,
                    now,
                    int(not failed),
                    json.dumps(detail, ensure_ascii=False),
                ),
            )
    except Exception:
        pass
    message = f"已回滚 {len(restored)} 个文件"
    if skipped:
        message += f"，跳过 {len(skipped)} 个"
    if failed:
        message += f"，失败 {len(failed)} 个"
    if conflicts and not force:
        message += "（存在后续修改冲突，已跳过；可确认强制回滚）"
    return {"ok": not failed, "message": message, **detail}


def notify_model(session_id: str, text: str) -> bool:
    """把回滚结果作为 SystemMessage 追加到会话 checkpoint(终态,不产生 pending 任务)。"""
    try:
        from langchain.messages import SystemMessage

        from nanocode_core import storage
        from nanocode_core.agent import agent as agent_graph
        from nanocode_core.api.runtime import config_for

        if not storage.has_thread(session_id):
            return False
        agent_graph.update_state(
            config_for(session_id),
            {"messages": [SystemMessage(content=text)]},
            as_node="llm_call",
        )
        return True
    except Exception:
        return False
