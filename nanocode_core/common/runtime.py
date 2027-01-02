"""运行时上下文:按线程(worker)隔离的停止信号、审批开关、思考强度与工作区。

这些值用 ContextVar 存:web 端每次运行(worker 线程)设置一份,工具执行期间轮询它们,
CLI 不设置就走默认值。这样同一个进程能同时跑多个会话而互不干扰。
"""

import contextvars
import ipaddress
import threading
from collections.abc import Callable
from pathlib import Path

from nanocode_core.settings import (
    APPROVAL_TOOLS,
    DEFAULT_CWD,
    DEFAULT_REASONING_EFFORT,
    MCP_APPROVAL_PREFIX,
    REASONING_EFFORTS,
)

# 停止信号:工具执行期间轮询它,从而实现真正的取消;CLI 不设置(始终为 None)
_stop_event: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "nanocode_stop_event", default=None
)


class ApprovalSwitch:
    """人工审批开关。

    Web 端绑定 session_id:每次审批判断都实时读取 sessions.approval_required(唯一真源),
    不依赖可能过期的线程/进程内快照;未绑定会话时(CLI/单测)使用 enabled 快照。
    """

    def __init__(self, enabled: bool = True, session_id: str = ""):
        self.enabled = enabled
        self.session_id = session_id
        # 与 /api/approval-mode 关闭操作共享的临界区锁 + 正在进入 interrupt 的意图标记
        self.lock = threading.RLock()
        self.pending_intent = False

    def __repr__(self) -> str:  # 便于调试/日志
        return (
            f"ApprovalSwitch(enabled={self.enabled}, session_id={self.session_id!r}, "
            f"pending_intent={self.pending_intent})"
        )


# None = 没有显式设置开关(CLI 场景),此时默认需要审批
_approval_switch: contextvars.ContextVar[ApprovalSwitch | None] = (
    contextvars.ContextVar("nanocode_approval_switch", default=None)
)
# 未绑定 ApprovalSwitch(CLI)时的进程级兜底锁,保证 begin_approval_interrupt 语义一致
_approval_fallback_lock = threading.RLock()

# 本次运行的思考强度(CLI 不设置,用默认值)
_reasoning_effort: contextvars.ContextVar[str] = contextvars.ContextVar(
    "nanocode_reasoning_effort", default=DEFAULT_REASONING_EFFORT
)

# 当前工作区(绝对路径);空串 = 用默认工作区
_workspace: contextvars.ContextVar[str] = contextvars.ContextVar(
    "nanocode_workspace", default=""
)

# 自进化模式开关(阶段 3 Web 入口设置):开启后 verify 对工作区干净度严格阻断,
# bash 走安全命令白名单。阶段 2 先只预留开关与严格/宽松分支。
_evolution_mode: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "nanocode_evolution_mode", default=False
)

# Review 模式:只读审查当前 git diff,工具集限制为只读工具
_review_mode: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "nanocode_review_mode", default=False
)

# /verify 命令:(是否本轮执行独立验收, 是否包含 --with-ui)
_verify_command: contextvars.ContextVar[tuple[bool, bool]] = contextvars.ContextVar(
    "nanocode_verify_command", default=(False, False)
)

# 子代理递归深度(max depth 1: 子代理内部不能再创建 subagent)
_subagent_depth: contextvars.ContextVar[int] = contextvars.ContextVar(
    "nanocode_subagent_depth", default=0
)

# 当前运行的事件推送回调(worker 设置成 events.put;CLI 为 None 时静默丢弃)
_event_sink: contextvars.ContextVar[Callable[[dict], None] | None] = contextvars.ContextVar(
    "nanocode_event_sink", default=None
)

# 当前会话 id(用于把工具大输出外部化到 data/scratch/<session_id>/;CLI/测试可为空)
_session_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "nanocode_session_id", default=""
)


# ------------------------------------------------------------- 停止信号
def set_stop_event(event: threading.Event | None):
    return _stop_event.set(event)


def reset_stop_event(token) -> None:
    _stop_event.reset(token)


def is_cancelled() -> bool:
    event = _stop_event.get()
    return event is not None and event.is_set()


# ------------------------------------------------------------- 审批开关
def set_approval_switch(switch: ApprovalSwitch | None):
    return _approval_switch.set(switch)


def reset_approval_switch(token) -> None:
    _approval_switch.reset(token)


def is_approval_required() -> bool:
    """当前运行是否需要对审批工具做人工审批(唯一实时入口)。

    绑定会话时每次调用都从 SQLite 重新读取 sessions.approval_required;
    读取异常或会话记录缺失时 fail-closed(返回 True),绝不因内存快照为关闭而放行。
    未设置开关的 CLI 场景默认询问。
    """
    switch = _approval_switch.get()
    if switch is None:
        return True
    session_id = str(getattr(switch, "session_id", "") or "")
    if session_id:
        try:
            from nanocode_core import storage

            meta = storage.get_session(session_id)
        except Exception:
            return True  # 无法确认持久化审批状态 -> fail-closed
        if meta is None:
            return True  # 会话记录缺失/已删除,无法确认 -> fail-closed
        return bool(meta["approval_required"])
    return bool(switch.enabled)


def tool_requires_approval(tool_name: str) -> bool:
    """工具本身是否属于必须人工审批的范围(bash/write/edit/job_start 与 MCP 动态工具)。"""
    name = str(tool_name or "")
    return name in APPROVAL_TOOLS or name.startswith(MCP_APPROVAL_PREFIX)


def should_request_approval(tool_name: str) -> bool:
    """审批弹窗的纯判断入口:工具在审批范围内且当前会话开关开启。"""
    return tool_requires_approval(tool_name) and is_approval_required()


def begin_approval_interrupt(tool_name: str) -> tuple[bool, ApprovalSwitch | None]:
    """原子判断并登记“即将进入 interrupt”的意图,供 tool_node 在任何执行前调用。

    与 /api/approval-mode 共享同一把锁:要么关闭开关先完成(本次判断读到 False,
    不弹窗直接执行),要么本函数先登记 pending_intent(关闭请求被拒绝并保持开启),
    不存在“检查无待审批 -> 关闭 -> interrupt 仍挂起”的中间态。
    """
    switch = _approval_switch.get()
    if not tool_requires_approval(tool_name):
        return False, switch
    lock = switch.lock if switch is not None else _approval_fallback_lock
    with lock:
        if not is_approval_required():
            return False, switch
        if switch is not None:
            switch.pending_intent = True
        return True, switch


def end_approval_interrupt(switch: ApprovalSwitch | None) -> None:
    """interrupt 已返回(批准/拒绝)后清除挂起意图标记。"""
    if switch is None:
        return
    with switch.lock:
        switch.pending_intent = False


# ------------------------------------------------------------- 思考强度
def set_reasoning_effort(effort: str | None):
    """设置本次运行的思考强度;不认识的值按默认处理。"""
    value = effort if effort in REASONING_EFFORTS else DEFAULT_REASONING_EFFORT
    return _reasoning_effort.set(value)


def reset_reasoning_effort(token) -> None:
    _reasoning_effort.reset(token)


def current_reasoning_effort() -> str:
    return _reasoning_effort.get()


# ------------------------------------------------------------- 工作区
def set_workspace(path: str | None):
    """设置本次运行的工作区(绝对路径);空值表示用默认工作区。"""
    return _workspace.set(path or "")


def reset_workspace(token) -> None:
    _workspace.reset(token)


def workspace() -> str:
    """当前工具/提示词使用的目录,没设置时回落到进程启动目录。"""
    return _workspace.get() or DEFAULT_CWD


# ------------------------------------------------------------- 自进化模式
def set_evolution_mode(enabled: bool):
    return _evolution_mode.set(bool(enabled))


def reset_evolution_mode(token) -> None:
    _evolution_mode.reset(token)


def evolution_mode() -> bool:
    """当前运行是否处于自进化模式(阶段 3 预留)。"""
    return _evolution_mode.get()


# ------------------------------------------------------------- Review / Subagent
def set_review_mode(enabled: bool):
    return _review_mode.set(bool(enabled))


def reset_review_mode(token) -> None:
    _review_mode.reset(token)


def review_mode() -> bool:
    """当前运行是否处于只读 Review 模式。"""
    return _review_mode.get()


def set_subagent_depth(depth: int):
    return _subagent_depth.set(max(0, int(depth)))


def reset_subagent_depth(token) -> None:
    _subagent_depth.reset(token)


def subagent_depth() -> int:
    return _subagent_depth.get()


def set_verify_command(enabled: bool, with_ui: bool = False):
    return _verify_command.set((bool(enabled), bool(with_ui)))


def reset_verify_command(token) -> None:
    _verify_command.reset(token)


def verify_command_mode() -> tuple[bool, bool]:
    """返回 (是否 /verify 命令, 是否包含 --with-ui)。"""
    return _verify_command.get()


# ------------------------------------------------------------- 会话 id
def set_session_id(session_id: str | None):
    return _session_id.set(str(session_id or ""))


def reset_session_id(token) -> None:
    _session_id.reset(token)


def current_session_id() -> str:
    return _session_id.get()


# ------------------------------------------------------------- 事件推送
def set_event_sink(sink: Callable[[dict], None] | None):
    return _event_sink.set(sink)


def reset_event_sink(token) -> None:
    _event_sink.reset(token)


def emit_event(event: dict) -> None:
    """把附加事件(verify_result / subagent_* 等)推给当前运行的流式队列;失败静默忽略。"""
    sink = _event_sink.get()
    if sink is None:
        return
    try:
        sink(event)
    except Exception:
        pass


def is_loopback_address(host: str) -> bool:
    """host 是否为回环/本机访问地址(测试客户端 testclient 视为本机)。"""
    text = (host or "").strip().strip("[]").lower()
    if not text:
        return False
    if text in ("localhost", "testclient"):
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def resolve_workspace(path: str | None) -> tuple[str, str]:
    """校验并规范化工作区路径,返回 (绝对路径, 错误信息)。

    空值表示"用默认工作区"(返回空串);路径不存在、不是目录时报错。
    """
    raw = (path or "").strip()
    if not raw:
        return "", ""
    try:
        resolved = Path(raw).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return "", f"工作区不存在: {raw}"
    if not resolved.is_dir():
        return "", f"不是目录: {raw}"
    return str(resolved), ""
