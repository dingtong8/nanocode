"""全局常量:模型名、各种上限与阈值。想调行为先看这里。"""

import os

from nanocode_core.config import DATA_DIR, PROJECT_ROOT

MODEL = (os.environ.get("MODEL") or "deepseek-flash").strip() or "deepseek-flash"

# 思考强度(DeepSeek reasoning_effort):none 关闭思考,low/high/max 打开思考并控制力度
REASONING_EFFORTS = ("none", "low", "high", "max")
DEFAULT_REASONING_EFFORT = "high"  # 与 DeepSeek 的默认一致

# 工作区与工具输出约束
DEFAULT_CWD = os.getcwd()  # 默认工作区:进程启动目录;web 端可按会话指定别的目录
MAX_OUTPUT = 30_000  # 流式展示/兜底上限(模型上下文由外部化阈值单独控制)
STREAM_TOOL_RESULT_MAX_CHARS = MAX_OUTPUT  # 流式 tool_end 事件的工具结果兜底上限
BASH_TIMEOUT = 30  # bash 命令超时(秒)
IGNORE_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "dist", "build"}

# Token 优化:工具输出外部化(写入项目 data/scratch/<session>/<tool_call>.txt)
TOOL_OUTPUT_OFFLOAD_CHARS = 4000  # 超过该字符数的工具结果只在历史保留摘要 + 路径
TOOL_OUTPUT_PREVIEW_CHARS = 500  # 通用摘要保留的输出开头字符数
TOOL_OUTPUT_SUMMARY_MAX_CHARS = 2000  # 外部化摘要总长度上限(不含路径头)
TOOL_OUTPUT_HARD_MAX_CHARS = 200_000  # 工具原始输出硬上限(超出截断后再外部化)
BASH_SUMMARY_LAST_LINES = 20  # bash 大输出摘要保留的最后行数
GREP_SUMMARY_MAX_PATHS = 50  # grep/glob 大输出摘要最多列出的路径数
TOOL_OFFLOAD_MAX_FILES = 200  # 每会话 scratch 文件数量上限(淘汰最旧)
TOOL_OFFLOAD_MAX_BYTES = 20 * 1024 * 1024  # 每会话 scratch 总字节上限

# Microcompact / 完整压缩
MICROCOMPACT_KEEP_TOOL_RESULTS = 6  # 最近 N 条工具结果保持完整
MICROCOMPACT_MIN_CHARS = 1000  # 更早且超过该长度的工具结果压成一行 stub
KEEP_RECENT_TURNS = 2  # 压缩时至少保留最近 N 个完整用户轮次
READ_DEFAULT_LINES = 400  # read 工具默认返回行数(大文件按 offset/limit 分段)

# 上下文管理:窗口大小、自动压缩阈值、压缩策略
CONTEXT_WINDOW_ENV = "NANOCODE_CONTEXT_WINDOW"  # 可用环境变量覆盖模型上下文窗口
DEFAULT_CONTEXT_WINDOW = 1_000_000  # deepseek-flash 默认上下文窗口(官方文档 1M tokens)


def _context_window() -> int:
    """从环境变量读取上下文窗口;未设置/非法值回落到默认值。"""
    raw = (os.environ.get(CONTEXT_WINDOW_ENV) or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_CONTEXT_WINDOW
    return value if value > 0 else DEFAULT_CONTEXT_WINDOW


CONTEXT_WINDOW = _context_window()
AUTO_COMPACT_RATIO = 0.75  # 用到窗口的 75% 时触发完整压缩
SOFT_COMPACT_RATIO = 0.65  # 软预算:接近窗口时更激进地微压缩旧工具结果
MAX_INPUT_TOKENS_ENV = "NANOCODE_MAX_INPUT_TOKENS"  # 可配置单轮最大输入 Token


def _max_input_tokens() -> int:
    """单轮最大输入 Token 预算;未配置时取窗口的 90%。"""
    raw = (os.environ.get(MAX_INPUT_TOKENS_ENV) or "").strip()
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value > 0:
        return value
    return max(1, int(CONTEXT_WINDOW * 0.9))


MAX_INPUT_TOKENS = _max_input_tokens()
KEEP_RECENT_MESSAGES = 10  # 自动压缩后原样保留的最近消息条数(按完整分组切)
KEEP_RECENT_TOKENS = 150_000  # 自动压缩后保留的近期上下文 token 下限
KEEP_RECENT_MANUAL_MESSAGES = 4  # 手动压缩保留得更少,否则刚聊几轮点压缩等于没压
KEEP_RECENT_MANUAL_TOKENS = 0  # 手动压缩不看 token 下限:点了就压,能压多少压多少
SUMMARY_MAX_TOKENS = 4000  # 摘要本身的最大输出
SUMMARY_MSG_MAX_CHARS = 8_000  # 送进摘要的单条消息最大字符数(头尾保留)
SUMMARY_INPUT_MAX_CHARS = 240_000  # 送进摘要的消息总字符上限

# Skills:技能目录与大小上限(全部位于项目目录内,不回退到用户主目录)
SKILL_FILE_NAME = "SKILL.md"  # 技能定义文件名
SKILLS_DIR_NAME = "skills"  # 技能目录名
WORKSPACE_SKILLS_DIR = os.path.join(".nanocode", SKILLS_DIR_NAME)  # 工作区级(相对工作区)
PROJECT_SKILLS_DIR = os.path.join(DATA_DIR, SKILLS_DIR_NAME)  # 项目级:<项目根>/data/skills
SKILLS_PROMPT_MAX_BYTES = 8 * 1024  # 注入系统提示词的 Skills 区块总字节上限
SKILL_BODY_MAX_BYTES = 32 * 1024  # load_skill 返回的 SKILL.md 正文字节上限

# CodeDock(浏览器内查看/编辑工作区文件)
CODE_MAX_FILE_BYTES = 1024 * 1024  # 可打开/编辑的单文件上限(1 MiB)
CODE_MAX_SAVE_BYTES = 2 * 1024 * 1024  # 保存请求内容上限(UTF-8 字节)
CODE_SYMBOL_LIMIT = 200  # Python 符号补全返回的符号数上限
CODE_TREE_MAX_ENTRIES = 500  # 单次列目录返回的最大条目数(超出截断并标记 truncated)

# 输入框 AI 补全(ghost text):独立轻量请求,不进入聊天历史/Agent loop
COMPLETION_INPUT_MAX_CHARS = 2048  # 输入草稿截断上限
COMPLETION_CONTEXT_MAX_CHARS = 2000  # 附带上下文截断上限
COMPLETION_OUTPUT_MAX_CHARS = 200  # 返回补全文本上限
COMPLETION_MAX_TOKENS = 128  # 补全模型最大输出
COMPLETION_TIMEOUT = 5  # 后端等待模型超时(秒);前端另有 3s AbortController 超时

# 质量门禁(verify 工具 / 写入后自动后置检查)
VERIFY_CMD_TIMEOUT = 120  # 单条命令超时(秒;配置可覆盖,上限 600)
VERIFY_OUTPUT_MAX_BYTES = 32 * 1024  # 单条命令输出上限(超出截断并提示)
VERIFY_SUMMARY_MAX_CHARS = 4000  # 回传模型/事件的摘要总长度上限
VERIFY_OUTPUT_PREVIEW_CHARS = 1200  # 摘要里展示的输出片段长度
VERIFY_KEY_LINES = 8  # 摘要里保留的关键错误行数
VERIFY_CANCEL_POLL = 0.2  # 等待子进程时轮询取消信号的间隔(秒)

# 子代理(隔离上下文,只回传摘要/变更提案)
SUBAGENT_DEFAULT_STEPS = 8
SUBAGENT_MAX_STEPS = 20
SUBAGENT_DEFAULT_TIMEOUT = 60.0  # 秒
SUBAGENT_MAX_TIMEOUT = 300.0
SUBAGENT_RESULT_MAX_CHARS = 2000  # 返回给主 Agent 的摘要硬上限(超出外部化)
SUBAGENT_FULL_RESULT_MAX_CHARS = 20_000  # 子代理完整结果保留上限(用于外部化回查)
SUBAGENT_TOOL_RESULT_MAX_CHARS = 6000  # 子代理内部单次工具结果上限

# MCP 客户端(仅 stdio;配置文件固定在项目根目录内,不读取用户主目录)
MCP_CONFIG_PATH = os.path.join(PROJECT_ROOT, ".nanocode", "mcp.json")
MCP_INIT_TIMEOUT = 8.0  # initialize / tools/list 超时(秒)
MCP_CALL_TIMEOUT = 30.0  # tools/call 超时(秒)
MCP_RESULT_MAX_CHARS = 30_000  # 工具结果上限
MCP_ARGS_MAX_CHARS = 64 * 1024  # 工具调用参数 JSON 大小上限
MCP_MAX_TOOLS_PER_SERVER = 64  # 单个 server 最多注册工具数

# 检查点快照/回滚
SNAPSHOT_MAX_FILE_BYTES = 1024 * 1024  # 单文件快照最大字节数(超出记 skipped)

# Review 模式只读工具白名单
REVIEW_ALLOWED_TOOLS = frozenset({"read", "grep", "glob", "git_diff", "load_skill"})

# 联网工具(DeepSeek 工具 API):只读接口,与模型共用同一个 API Key
WEB_TIMEOUT = 60  # 单次请求超时(秒)
WEB_RETRIES = 2  # 408/429/5xx 的重试次数
WEB_RETRY_BACKOFF = 1.5  # 重试退避基数(秒),第 n 次等 BACKOFF * 2**n

# Agent loop:工具循环步数上限(按 LLM 调用次数计,不用 LangGraph 的 recursion_limit 兜底)
MAX_LLM_CALLS = 200

# 人工审批:这些工具会改文件或执行命令,可以要求用户批准后才执行(定义在安全内核)
from nanocode_core.safety import APPROVAL_TOOLS  # noqa: E402  (稳定内核,见 safety.py)

# 自进化仍可调用的工具:verify/门禁工具在自进化模式走内置 verify.py,不重复跑
MCP_APPROVAL_PREFIX = "mcp__"  # MCP 动态工具名统一前缀;调用时复用现有人工审批闸门

# 工具结果里的固定文案(前后端都按它们判断取消/拒绝/中断)
CANCELLED_TOOL_RESULT = "error: cancelled by user"
REJECTED_TOOL_RESULT = "error: tool call rejected by user (未通过人工审批)"
INTERRUPTED_TOOL_RESULT = "error: tool call was interrupted before returning a result"
