"""会话运行相关接口:发消息、停止、恢复、压缩、人工审批。"""

import queue
import threading

from fastapi import APIRouter
from fastapi.responses import JSONResponse, StreamingResponse
from langchain.messages import HumanMessage, SystemMessage

from nanocode_core import storage
from nanocode_core.agent import llm, review, verify as verify_checks
from nanocode_core.api.runtime import (
    SESSIONS,
    SESSIONS_LOCK,
    Session,
    get_session,
    reload_approval_required,
)
from nanocode_core.api.schemas import (
    ApproveRequest,
    ChatRequest,
    CompactRequest,
    CompletionRequest,
    EvolutionRequest,
    SessionRequest,
    validate_images,
)
from nanocode_core.api.snapshot import has_pending_work, pending_approval
from nanocode_core.api.stream import conflict_response, error_stream, stream_response
from nanocode_core.api.worker import agent_worker
from nanocode_core.common.runtime import resolve_workspace
from nanocode_core.common.text import message_text
from nanocode_core.settings import (
    COMPLETION_CONTEXT_MAX_CHARS,
    COMPLETION_INPUT_MAX_CHARS,
    COMPLETION_OUTPUT_MAX_CHARS,
    COMPLETION_TIMEOUT,
    DEFAULT_CWD,
    REASONING_EFFORTS,
)

router = APIRouter()


# -------------------------------------------------------- 启动 worker 的公共流程
def spawn_worker_locked(
    session: Session,
    events: queue.Queue,
    user_message: str | None,
    message: str | None = None,
    compact_request: dict | None = None,
    approval: str | None = None,
    images: list[str] | None = None,
    review_mode: bool = False,
    verify_request: bool = False,
    verify_ui: bool = False,
) -> None:
    """在已持有 session.lock 的前提下启动 worker;启动失败会释放锁。"""
    session.stop_event.clear()
    storage.touch_session(
        session.session_id, message=message, status=storage.STATUS_RUNNING
    )
    thread = threading.Thread(
        target=agent_worker,
        args=(
            session,
            events,
            user_message,
            compact_request,
            approval,
            images,
            review_mode,
            verify_request,
            verify_ui,
        ),
        daemon=True,
    )
    try:
        thread.start()
    except Exception:
        storage.touch_session(session.session_id, status=storage.STATUS_IDLE)
        session.lock.release()
        raise


def start_run(
    session: Session,
    session_id: str,
    *,
    user_message: str | None = None,
    compact_request: dict | None = None,
    approval: str | None = None,
    images: list[str] | None = None,
    message: str | None = None,
    review_mode: bool = False,
    verify_request: bool = False,
    verify_ui: bool = False,
    precondition=None,
) -> StreamingResponse | JSONResponse:
    """拿到会话锁后启动一次运行并返回流式响应;拿不到锁/前置检查失败时返回错误响应。

    precondition 是一个返回错误文案(或 None)的函数,在拿到锁之后、起线程之前调用
    (例如「没有可恢复的中断点」「有未完成的任务不能压缩」这类要对锁内状态判断的检查)。
    """
    if not session.lock.acquire(blocking=False):
        return conflict_response()
    events: queue.Queue = queue.Queue()
    try:
        if precondition is not None:
            problem = precondition()
            if problem:
                session.lock.release()
                return error_stream(problem)
        spawn_worker_locked(
            session,
            events,
            user_message,
            message=message,
            compact_request=compact_request,
            approval=approval,
            images=images,
            review_mode=review_mode,
            verify_request=verify_request,
            verify_ui=verify_ui,
        )
    except Exception as err:
        if session.lock.locked():
            session.lock.release()
        return error_stream(f"{type(err).__name__}: {err}")
    return stream_response(session_id, events)


# -------------------------------------------------------- 路由
@router.post("/api/chat")
def chat(req: ChatRequest):
    """发一条用户消息(可带图片/工作区/审批开关/思考强度),流式返回本轮事件"""
    session_id, session = get_session(req.session_id.strip())
    message = req.message.strip()
    images = [url for url in req.images if url]
    if not message and not images:
        return error_stream("消息不能为空")
    image_error = validate_images(images)
    if image_error:
        return error_stream(image_error)
    # 工作区:前端选好的目录随消息一起带上来;校验放在拿锁之前,失败直接返回
    workspace = session.workspace
    if req.workspace is not None:
        workspace, workspace_error = resolve_workspace(req.workspace)
        if workspace_error:
            return error_stream(workspace_error)

    if not session.lock.acquire(blocking=False):
        return conflict_response()
    events: queue.Queue = queue.Queue()
    try:
        # 人工审批开关以后端会话持久化字段为唯一真源:已有会话忽略请求里的旧值并重新读取,
        # 只有新会话首条消息才接受请求体给出的初始开关。
        is_new_session = storage.get_session(session_id) is None
        if is_new_session:
            if req.approval_required is not None:
                session.approval_switch.enabled = bool(req.approval_required)
        else:
            reload_approval_required(session)
        if req.reasoning_effort:
            session.reasoning_effort = (
                req.reasoning_effort
                if req.reasoning_effort in REASONING_EFFORTS
                else storage.DEFAULT_REASONING_EFFORT
            )
        session.workspace = workspace
        if req.evolution is not None:
            session.evolution = bool(req.evolution)
        # 斜杠命令:/review 只读审查; /verify [--with-ui] 普通模式独立验收
        is_review, _ = review.parse_review_command(message)
        is_verify, verify_ui = verify_checks.parse_verify_command(message)
        # 先确保会话行存在并持久化本轮设置,再启动 worker(worker 启动时会重新读取审批字段)
        storage.touch_session(session_id, message=message, status=storage.STATUS_RUNNING)
        if is_new_session:
            # 已有会话的审批字段已由 /api/approval-mode 持久化,这里不再回写以免并发覆盖
            storage.set_approval_required(session_id, session.approval_switch.enabled)
        storage.set_reasoning_effort(session_id, session.reasoning_effort)
        storage.set_workspace(session_id, session.workspace)
        storage.set_evolution(session_id, session.evolution)
        spawn_worker_locked(
            session,
            events,
            message,
            message=message,
            images=images or None,
            review_mode=is_review,
            verify_request=is_verify,
            verify_ui=verify_ui,
        )
    except Exception as err:
        if session.lock.locked():
            session.lock.release()
        return error_stream(f"{type(err).__name__}: {err}")
    # meta 事件里带上该会话实际使用的工作区
    return stream_response(session_id, events, session.workspace or DEFAULT_CWD)


COMPLETION_SYSTEM_PROMPT = (
    "You are an inline autocomplete for a coding agent's chat input box. "
    "Continue the user's draft naturally and concisely in the same language. "
    "Return ONLY the text to append after the draft: do not repeat the draft, "
    "do not explain, do not use markdown fences. If the draft ends mid-sentence, "
    "include the needed leading space or punctuation."
)


def _clean_completion(raw: str, draft: str) -> str:
    """清洗模型补全:只留首行、去掉重复草稿前缀、限制长度;保留必要的行首空格。"""
    text = (raw or "").replace("\r\n", "\n").lstrip("\n")
    if not text.strip():
        return ""
    line = text.splitlines()[0].rstrip()
    if line.startswith(draft):
        line = line[len(draft) :]
    return line[:COMPLETION_OUTPUT_MAX_CHARS]


@router.post("/api/completion")
def completion(req: CompletionRequest):
    """输入框 AI 补全(ghost text):独立轻量提示,不进聊天历史、不触发 Agent loop。

    任何失败/超时都返回空补全(HTTP 200),前端静默忽略。
    """
    draft = req.input[-COMPLETION_INPUT_MAX_CHARS:]
    if len(draft.strip()) < 3:
        return {"completion": ""}
    context = req.context[-COMPLETION_CONTEXT_MAX_CHARS:].strip()
    user_prompt = (
        (f"Recent conversation context (for tone only):\n{context}\n\n" if context else "")
        + f"Draft:\n{draft}\n\nContinuation:"
    )
    result: dict[str, str] = {}

    def run() -> None:
        try:
            from nanocode_core.agent.usage import invoke_with_usage

            response = invoke_with_usage(
                llm.completion_model(),
                [
                    SystemMessage(content=COMPLETION_SYSTEM_PROMPT),
                    HumanMessage(content=user_prompt),
                ],
                session_id=req.session_id.strip()[:100],
                call_type="input_completion",
            )
            result["text"] = message_text(response.content)
        except Exception:
            result["text"] = ""

    try:
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(COMPLETION_TIMEOUT)
        if worker.is_alive():
            return {"completion": ""}
        return {"completion": _clean_completion(result.get("text", ""), draft)}
    except Exception:
        return {"completion": ""}


@router.post("/api/evolution")
def evolution(req: EvolutionRequest):
    """会话级自进化模式开关:与人工审批开关独立,持久化到 sessions 表。"""
    session_id = req.session_id.strip()
    if not session_id or storage.get_session(session_id) is None:
        return {"ok": False, "error": "会话不存在"}
    session_id, session = get_session(session_id)
    session.evolution = bool(req.evolution)
    storage.set_evolution(session_id, session.evolution)
    return {"ok": True, "session_id": session_id, "evolution": session.evolution}


@router.post("/api/stop")
def stop(req: SessionRequest):
    """停止当前运行:置位 stop_event,工具会尽快中止并由 worker 收尾"""
    with SESSIONS_LOCK:
        session = SESSIONS.get(req.session_id.strip())
    if session:
        session.stop_event.set()
    return {"ok": True}


@router.post("/api/resume")
def resume(req: SessionRequest):
    """从最后一个 checkpoint 继续被停止的运行(进程重启后仍可用)"""
    session_id = req.session_id.strip()
    if not session_id or not storage.has_thread(session_id):
        return error_stream("会话不存在")
    session_id, session = get_session(session_id)
    return start_run(
        session,
        session_id,
        precondition=lambda: (
            None if has_pending_work(session_id) else "没有可恢复的中断点"
        ),
    )


@router.post("/api/compact")
def compact(req: CompactRequest):
    """主动压缩上下文:把旧消息换成摘要,只保留最近几条原文(流式返回进度)"""
    session_id = req.session_id.strip()
    if not session_id or not storage.has_thread(session_id):
        return error_stream("会话不存在")
    session_id, session = get_session(session_id)
    return start_run(
        session,
        session_id,
        compact_request={"focus": req.focus},
        precondition=lambda: (
            # 有挂起任务时压缩会与 checkpoint 里的中断点交错,先让用户恢复或停止
            "该会话有未完成的任务,请先继续运行或停止后再压缩"
            if has_pending_work(session_id)
            else None
        ),
    )


@router.post("/api/approve")
def approve(req: ApproveRequest):
    """人工审批:批准或拒绝 bash/write/edit 的工具调用,批准后继续运行"""
    session_id = req.session_id.strip()
    if not session_id or not storage.has_thread(session_id):
        return error_stream("会话不存在")
    session_id, session = get_session(session_id)

    def check() -> str | None:
        pending = pending_approval(session_id)
        if pending is None:
            return "没有待审批的工具调用"
        if req.tool_call_id and pending["id"] != req.tool_call_id:
            # 前端点的是旧的弹窗(会话已被别的窗口处理过),不要误批当前这一个
            return "待审批的工具调用已变化,请刷新会话后重试"
        return None

    return start_run(
        session,
        session_id,
        approval="approve" if req.decision == "approve" else "reject",
        precondition=check,
    )
