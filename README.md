# loopwrightLGH

**loopwrightLGH** 是一个极简编码 Agent harness：入口脚本 `nanocode.py` + FastAPI/HTML Web 界面。Agent 的 ReAct 循环用 **LangGraph 状态图** 编排，CLI 与 Web 共用同一张图，支持人工审批、checkpoint 停止 / 恢复和 todo 任务清单。

## 快速启动

需要 Python 3.12+ 和 DeepSeek API Key。本项目约定见 [AGENTS.md](./AGENTS.md)：命令一律用 pwsh，依赖与运行一律用 uv（虚拟环境 .venv）。

```powershell
uv sync                                # 安装 / 同步依赖到 .venv
$env:DEEPSEEK_API_KEY = 你的 DeepSeek API Key
# 可选：指定模型，默认 deepseek-flash
# $env:MODEL = deepseek-chat

uv run uvicorn web_server:app --host 127.0.0.1 --port 8001 --reload   # Web 界面 → http://127.0.0.1:8001
uv run python nanocode.py                                             # 命令行模式
```

bash / macOS / Linux 用户把 `$env:` 写成 `export DEEPSEEK_API_KEY=...` 即可。

也可以把 `.env.example` 复制成 `.env` 作为参考（程序本身只读环境变量）。

## 状态图

```
START → agent ──(bash/write)──→ approve ──(interrupt/resume)──→ tools ──→ agent
             ├──(read/todo)───→ tools ──→ agent
             ├──(无 tool_calls)──→ END
             └──(达到步数上限)───→ limit → END
```

- `agent`：调模型，把回复和 tool_calls 写入 `messages`（`AgentState.messages` 由 `add_messages` reducer 归并）
- `approve`：对 `bash` / `write` 调用执行 `interrupt()`，等待 `Command(resume=...)` 返回审批决定；多个敏感调用按顺序逐个审批
- `tools`：执行 tool call，回填 `ToolMessage`；被拒绝的工具不执行，返回拒绝错误给模型；`todo` 同步更新 `AgentState.todos`
- `limit`：到达 `MAX_AGENT_STEPS`（默认 20）时给未响应的 tool call 补占位消息，保证历史对 API 仍合法

图使用 `InMemorySaver` checkpointer，按 `thread_id`（Web 中即 `session_id`）保存状态，支持：

- **停止 / 恢复**：停止后 checkpoint 停留在最后一个完成的 super-step，`resume_turn` / `resume_turn_stream` 从断点继续
- **审批**：`pending_interrupt(thread_id)` 查询待审批请求，`approve_turn` / `approve_turn_stream` 以 `Command(resume=decision)` 恢复

主要入口：

- `run_turn(messages, hooks, system_prompt, thread_id)`：一次性跑完整张图，返回最终消息列表
- `run_turn_stream(...)`：逐节点流式执行，每完成一个节点回调一次 `on_node`
- `resume_turn` / `resume_turn_stream`：恢复被停止的回合
- `approve_turn` / `approve_turn_stream`：提交审批决定并继续执行
- `graph_spec()`：把 `GRAPH.get_graph()` 的节点与边导出为 JSON，供前端绘制拓扑

节点通过 `config["configurable"]` 中的回调上报进度：`on_assistant` / `on_node` / `on_tool_start` / `on_tool_output` / `on_tool_end` / `on_tool_rejected` / `on_todos` / `on_interrupt` / `on_stopped` / `on_notice`，以及 `should_stop` 停止检查回调。CLI 用它们打印终端输出，Web 用它们推送 NDJSON 事件。

## 工具

| 工具 | 参数 | 审批 | 说明 |
| --- | --- | --- | --- |
| `bash` | `cmd` | 需要 | 执行 Shell 命令，实时回传输出，超时 30 秒，停止时可终止子进程 |
| `write` | `path`、`content` | 需要 | 创建或覆盖文件，自动创建父目录 |
| `read` | `path`、`offset?`、`limit?` | 不需要 | 读取文件，返回带行号的内容 |
| `todo` | `todos: [{content, status}]` | 不需要 | 更新会话任务清单，`status` 为 `pending` / `in_progress` / `completed` |

工具定义集中在 `nanocode.py` 的 `TOOLS` 里，`make_schema()` 自动生成 OpenAI 兼容的 function calling 描述。

CLI 中 `bash` / `write` 会弹出 `Allow this call? [y/N]`；`Ctrl+C` 暂停当前回合并保留 checkpoint，`/resume` 继续，`/c` 清空，`/q` 退出。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 单页前端 |
| GET | `/api/health` | 模型、cwd、是否配置 Key、步数上限 |
| GET | `/api/graph` | 节点与边（前端据此绘制拓扑面板） |
| GET | `/api/workspace/list` | 浏览目录（`path` 查询参数），供工作目录选择弹窗使用 |
| POST | `/api/workspace` | `{session_id, path}` 设置当前会话工作目录 |
| POST | `/api/chat` | `{message, session_id}` → NDJSON 事件流 |
| POST | `/api/stop` | 停止当前会话执行，保存 checkpoint |
| POST | `/api/resume` | 从停止的 checkpoint 继续执行 |
| POST | `/api/approve` | `{session_id, approved}` 审批工具调用并继续 |
| POST | `/api/permission` | `{session_id, mode}` 设置权限模式：`interactive`（交互模式）或 `full`（放飞模式） |
| POST | `/api/reset` | 清空指定会话上下文和 checkpoint |

NDJSON 事件类型：`meta`、`assistant`、`node`、`approval_request`（`id`/`name`/`args`）、`tool_start`、`tool_output`、`tool_end`、`tool_rejected`、`todos`（`todos`）、`stopped`（`paused`）、`notice`、`error`、`done`。

## Web 功能

- 多轮会话上下文，支持清空会话
- 顶栏紧凑工作目录入口：只显示目录名，点击打开目录选择弹窗，可浏览目录或输入路径切换
- 工具沙箱：`read` / `write` 路径必须位于当前工作目录内，`bash` 以工作目录为 `cwd` 并拦截 `..`、`~`、环境路径变量和工作目录外的绝对路径
- 按节点顺序流式展示 AI 回复、工具调用与实时输出
- 右侧 LangGraph 拓扑面板：当前节点高亮、步数、工具调用计数
- 顶栏权限模式下拉框：
  - **🛡 交互模式**（默认）：`bash` / `write` 执行前弹出审批卡片
  - **⚡ 放飞模式**：`bash` / `write` 自动执行，不弹出审批按钮
- 敏感工具审批卡片：展示命令 / 文件内容，支持允许或拒绝
- 停止 / 继续按钮：基于 checkpoint 暂停和恢复执行
- 右侧「任务清单」面板：展示 `todo` 工具的进度与状态

## 安全提示

`bash` 与 `write` 默认在交互模式下需要人工审批；切换到放飞模式后会自动执行，请谨慎使用。工具路径限制在工作目录沙箱内，`bash` 的路径拦截为启发式防护，不能替代操作系统级隔离；Shell 命令仍以当前用户权限执行。API Key 通过环境变量读取，请仅在本地受信任环境运行，不要将服务直接暴露到公网，也不要将真实密钥提交到仓库。
