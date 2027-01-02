"""会话接口:列表、详情(还原历史 turns)、删除,以及会话级设置(工作区、思考强度、审批开关)。"""

import uuid
from pathlib import Path

from fastapi import APIRouter

from nanocode_core import jobs, storage
from nanocode_core.agent import snapshots
from nanocode_core.api.runtime import (
    SESSIONS,
    SESSIONS_LOCK,
    config_for,
    get_session,
    reload_approval_required,
)
from nanocode_core.api.schemas import (
    ApprovalModeRequest,
    ForkRequest,
    ReasoningEffortRequest,
    RollbackRequest,
    WorkspaceRequest,
)
from nanocode_core.api.snapshot import (
    has_pending_work,
    load_context,
    load_messages,
    messages_to_turns,
    pending_approval,
    snapshot_compaction,
    snapshot_summary,
    state_values,
)
from nanocode_core.api.stream import workspace_or_default
from nanocode_core.common.runtime import resolve_workspace
from nanocode_core.settings import DEFAULT_CWD, IGNORE_DIRS, REASONING_EFFORTS

router = APIRouter()


# ---------------------------------------------------------------- 列表 / 详情 / 删除
@router.get("/api/sessions")
def sessions():
    """会话列表:按最近活动时间倒序,数据来自 SQLite sessions 表"""
    return {"sessions": storage.list_sessions()}


@router.get("/api/sessions/{session_id}")
def session_detail(session_id: str):
    """读取某个会话的元数据 + 从 checkpoint 还原出的完整对话历史"""
    meta = storage.get_session(session_id)
    if meta is None:
        return {"error": "会话不存在"}
    running = meta["status"] == storage.STATUS_RUNNING
    can_resume = not running and has_pending_work(session_id)
    approval = pending_approval(session_id)
    turns = messages_to_turns(
        load_messages(session_id),
        mark_running=running,
        mark_paused=can_resume and not running,
        awaiting_id=(approval or {}).get("id", ""),
    )
    snapshots.attach_to_turns(turns, session_id)
    return {
        **meta,
        "can_resume": can_resume,
        "approval_required": bool(meta["approval_required"]),
        # 实际工作区:库里存的为空时回落到默认工作区
        "workspace": workspace_or_default(str(meta.get("workspace") or "")),
        "pending_approval": approval,
        "turns": turns,
        "context": load_context(session_id),
        "summary": str(snapshot_summary(session_id)),
        "compaction": snapshot_compaction(session_id),
    }


@router.delete("/api/sessions/{session_id}")
def delete_session(session_id: str):
    """删除会话:先通知正在运行的 worker 停止,再清掉记录与 checkpoint 状态"""
    existed = delete_session_safely(session_id)
    stop_session_jobs(session_id)
    return {"ok": True, "existed": existed}


# ---------------------------------------------------------------- 回滚 / 分支
@router.get("/api/sessions/{session_id}/rollback")
def rollback_preview(session_id: str, message_id: str = ""):
    """预览某条助手消息修改过的文件、冲突状态(不修改任何文件)。"""
    if storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    if not message_id.strip():
        return {"ok": False, "error": "缺少 message_id"}
    return snapshots.preview(session_id, message_id.strip())


@router.post("/api/sessions/{session_id}/rollback")
def rollback_turn(session_id: str, req: RollbackRequest):
    """回滚某条助手消息修改过的文件(冲突默认跳过,force=True 强制覆盖;写审计日志)。"""
    meta = storage.get_session(session_id)
    if meta is None:
        return {"ok": False, "error": "会话不存在"}
    if meta.get("status") == storage.STATUS_RUNNING:
        return {"ok": False, "error": "会话正在运行，请先停止后再回滚"}
    if has_pending_work(session_id):
        return {"ok": False, "error": "会话有未完成的挂起任务，请先处理后再回滚"}
    message_id = req.message_id.strip()
    result = snapshots.rollback(session_id, message_id, force=bool(req.force))
    if "restored" in result:
        lines = [f"[rollback] 用户回滚了消息 {message_id} 的修改: {result.get('message')}"]
        if result.get("restored"):
            lines.append("restored: " + ", ".join(result["restored"]))
        if result.get("skipped"):
            lines.append(
                "skipped: "
                + ", ".join(f"{item['path']} ({item['reason']})" for item in result["skipped"])
            )
        if result.get("failed"):
            lines.append(
                "failed: "
                + ", ".join(f"{item['path']} ({item['reason']})" for item in result["failed"])
            )
        result["notified_model"] = snapshots.notify_model(session_id, "\n".join(lines))
    return result


@router.post("/api/sessions/{session_id}/fork")
def fork_session(session_id: str, req: ForkRequest):
    """从某条消息 fork 新会话:只复制前缀消息生成一份新 checkpoint,原会话不受影响。"""
    parent = storage.get_session(session_id)
    if parent is None:
        return {"ok": False, "error": "会话不存在"}
    if parent.get("status") == storage.STATUS_RUNNING:
        return {"ok": False, "error": "会话正在运行，请先停止后再分支"}
    if has_pending_work(session_id):
        return {"ok": False, "error": "会话有未完成的挂起任务，请先处理后再分支"}
    messages = load_messages(session_id)
    if not messages:
        return {"ok": False, "error": "会话没有可分支的消息"}
    message_id = req.message_id.strip()
    if message_id:
        cut = next(
            (i for i, msg in enumerate(messages) if str(getattr(msg, "id", None) or "") == message_id),
            -1,
        )
        if cut < 0:
            return {"ok": False, "error": "找不到指定消息"}
        prefix = messages[: cut + 1]
    else:
        prefix = messages
        message_id = str(getattr(prefix[-1], "id", None) or "")

    from nanocode_core.agent import agent as agent_graph

    new_id = str(uuid.uuid4())
    try:
        agent_graph.update_state(
            config_for(new_id),
            {
                "messages": prefix,
                "llm_calls": 0,
                "verify": None,
                # 父会话 summary 是全量压缩摘要,无法可靠切回分支点之前;保守清空,
                # 子会话只继承分支点之前的可见消息前缀,不带入分支点之后的内容。
                "summary": "",
                "compaction": None,
                "compact_request": None,
            },
            as_node="llm_call",
        )
    except Exception as err:
        try:
            storage.checkpointer.delete_thread(new_id)
        except Exception:
            pass
        return {"ok": False, "error": f"创建分支状态失败: {type(err).__name__}: {err}"}
    meta = storage.create_fork_session(new_id, parent, message_id)
    return {
        "ok": True,
        "session_id": new_id,
        "title": meta.get("title", ""),
        "parent_session_id": session_id,
        "fork_from_message_id": message_id,
    }


# ---------------------------------------------------------------- 会话级设置
@router.post("/api/workspace")
def workspace(req: WorkspaceRequest):
    """切换会话的工作区:下一轮生效,持久化到 sessions 表。

    空串表示回到默认工作区(进程启动目录);目录不存在/不是目录时报错。
    """
    session_id = req.session_id.strip()
    if not session_id or storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    resolved, error = resolve_workspace(req.workspace)
    if error:
        return {"ok": False, "error": error}
    session_id, session = get_session(session_id)
    session.workspace = resolved
    storage.set_workspace(session_id, resolved)
    return {
        "ok": True,
        "session_id": session_id,
        "workspace": resolved or DEFAULT_CWD,
        "is_default": not resolved,
    }


@router.get("/api/fs/dirs")
def fs_dirs(path: str = ""):
    """目录浏览:列出某个目录下的子目录(给前端的「选择工作区」用)。"""
    raw = path.strip() or DEFAULT_CWD
    resolved, error = resolve_workspace(raw)
    if error:
        return {"ok": False, "error": error}
    try:
        entries = sorted(
            (each for each in Path(resolved).iterdir() if each.is_dir()),
            key=lambda each: each.name.lower(),
        )
        dirs = [
            {"name": each.name, "path": str(each)}
            for each in entries
            if each.name not in IGNORE_DIRS and not each.name.startswith(".")
        ]
    except OSError as err:
        return {"ok": False, "error": f"读取目录失败: {err}"}
    parent = str(Path(resolved).parent)
    return {
        "ok": True,
        "path": resolved,
        "parent": "" if parent == resolved else parent,
        "dirs": dirs,
    }


@router.post("/api/reasoning-effort")
def reasoning_effort(req: ReasoningEffortRequest):
    """会话级思考强度:立即生效(下一轮就用新值),持久化到 sessions 表。"""
    session_id = req.session_id.strip()
    if not session_id or storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    if req.effort not in REASONING_EFFORTS:
        return {"ok": False, "error": f"不支持的思考强度: {req.effort}"}
    session_id, session = get_session(session_id)
    session.reasoning_effort = req.effort
    storage.set_reasoning_effort(session_id, req.effort)
    return {"ok": True, "session_id": session_id, "reasoning_effort": req.effort}


@router.post("/api/approval-mode")
def approval_mode(req: ApprovalModeRequest):
    """会话级人工审批开关:开启后 bash/write/edit/job_start 执行前需弹窗批准。

    立即生效(本轮也生效):开关对象被正在运行的 worker 共享,翻转后下一个工具调用就走新
    策略。持久化到 sessions 表,重开会话/重启服务后保持。
    """
    session_id = req.session_id.strip()
    if not session_id or storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    session_id, session = get_session(session_id)
    switch = session.approval_switch
    # 与 tool_node 的 begin_approval_interrupt 共用同一把锁,消除“检查无待审批 ->
    # 关闭开关 -> interrupt 仍挂起”的竞态;前端置灰只是 UX,不是安全边界。
    with switch.lock:
        if not req.enabled:
            try:
                pending = pending_approval(session_id)
            except Exception as err:
                return {"ok": False, "error": f"无法确认待审批状态: {err}"}
            if switch.pending_intent or pending is not None:
                # 已经有(或正在进入)挂起的待审批:闸门必须保持开启,否则 interrupt 的
                # resume 值没有地方消费(用户点「拒绝」会被悄悄丢弃) —— 先处理完再关
                return {"ok": False, "error": "有工具调用等待人工审批，请先批准或拒绝"}
        session.approval_switch.enabled = bool(req.enabled)
        storage.set_approval_required(session_id, bool(req.enabled))
        # 落库后回读,返回持久化确认值给前端
        actual = reload_approval_required(session)
        return {
            "ok": True,
            "session_id": session_id,
            "approval_required": bool(actual),
        }


# ---------------------------------------------------------------- 删除会话的细节
def stop_session_jobs(session_id: str) -> None:
    """会话被删除时,把它名下的后台任务一起停掉并移除(不然会留下孤儿进程)。"""
    if not session_id:
        return
    for job in jobs.JOBS.list(session_id):
        try:
            jobs.JOBS.remove(job.id)
        except Exception:
            pass


def delete_session_safely(session_id: str) -> bool:
    """删除会话记录与 checkpoint,避免运行中的 worker 收尾时把记录写回来。

    worker 持有 session.lock 直到收尾完成。正在运行时先标记 deleted 并请求停止,
    等待它退出后由本函数统一清理;若等待超时则先删库,worker 的 finally 会再清一次。
    """
    existed = storage.get_session(session_id) is not None
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if session is not None and session.lock.locked():
        session.deleted = True
        session.stop_event.set()
        if session.lock.acquire(timeout=5.0):
            try:
                should_cleanup = False
                with SESSIONS_LOCK:
                    # 若 worker 已清理并移除了自己,这里可能已是新会话或不存在,
                    # 不能再删一次,否则会误删同 id 的新会话。
                    if SESSIONS.get(session_id) is session:
                        SESSIONS.pop(session_id, None)
                        should_cleanup = True
                if should_cleanup:
                    storage.delete_session(session_id)
            finally:
                session.lock.release()
            return existed
        # 等待超时:先删库保证列表立刻消失;worker 退出时 finally 会再清 checkpoint
        storage.delete_session(session_id)
        return existed
    with SESSIONS_LOCK:
        if SESSIONS.get(session_id) is session:
            SESSIONS.pop(session_id, None)
    return storage.delete_session(session_id)
