# nanocode-web

极简编码 Agent `nanocode.py` + FastAPI/HTML Web 界面。Agent 的 ReAct 循环用 **LangGraph 状态图** 编排，CLI 与 Web 共用同一张图。

## 快速启动

需要 Python 3.12+ 和 DeepSeek API Key。本项目约定见 [AGENTS.md](./AGENTS.md)：命令一律用 pwsh，依赖与运行一律用 uv（虚拟环境 .venv）。

```powershell
uv sync                                # 安装 / 同步依赖到 .venv
$env:DEEPSEEK_API_KEY = 你的 DeepSeek API Key
# 可选：指定模型，默认 deepseek-flash
# $env:MODEL = deepseek-chat

uv run uvicorn web_server:app --host 127.0.0.1 --port 8001   # Web 界面 → http://127.0.0.1:8001
uv run python nanocode.py                                    # 命令行模式
```

bash / macOS / Linux 用户把 `$env:` 写成 `export DEEPSEEK_API_KEY=...` 即可。

也可以把 `.env.example` 复制成 `.env` 作为参考（程序本身只读环境变量）。

## 状态图

```
START → agent ──(有 tool_calls)──→ tools ──→ agent
             ├──(无 tool_calls)──→ END
             └──(达到步数上限)───→ limit → END
```

- `agent`：调模型，把回复和 tool_calls 写入 `messages`（`AgentState.messages` 由 `add_messages` reducer 归并）
- `tools`：执行上一条 AIMessage 请求的每个 tool call，回填 `ToolMessage`
- `limit`：到达 `MAX_AGENT_STEPS`（默认 20）时给未响应的 tool call 补占位消息，保证历史对 API 仍合法

入口有三个：

- `run_turn(messages, hooks, system_prompt)`：一次性跑完整张图，返回最终消息列表，CLI 使用
- `run_turn_stream(messages, hooks, system_prompt)`：以 `stream_mode` 为 updates 的流式方式逐节点执行，每完成一个节点回调一次 `on_node`，Web 使用
- `graph_spec()`：把 `GRAPH.get_graph()` 的节点与边导出为 JSON，供前端绘制拓扑

节点通过 `config["configurable"]` 中的回调上报进度：`on_assistant` / `on_node`（由 `run_turn_stream` 在每个节点结束后触发）/ `on_tool_start` / `on_tool_output` / `on_tool_end` / `on_notice`。CLI 用它们打印终端输出，Web 用它们推送 NDJSON 事件。

## 工具

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `bash` | `cmd` | 执行 Shell 命令，实时回传输出，超时 30 秒 |
| `read` | `path`、`offset?`、`limit?` | 读取文件，返回带行号的内容 |

工具定义集中在 `nanocode.py` 的 `TOOLS` 里，`make_schema()` 会自动生成 OpenAI 兼容的 function calling 描述；新增工具只需往 `TOOLS` 加一项。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 单页前端 |
| GET | `/api/health` | 模型、cwd、是否配置 Key、步数上限 |
| GET | `/api/graph` | 节点与边（前端据此绘制拓扑面板） |
| POST | `/api/chat` | `{message, session_id}` → NDJSON 事件流 |
| POST | `/api/reset` | 清空指定会话上下文 |

`/api/chat` 事件类型：`meta`（`session_id`）、`assistant`（`content`）、`node`（节点名，`agent` 节点带 `step`）、`tool_start`（`id`/`name`/`args`）、`tool_output`（`id`/`data`）、`tool_end`（`id`/`result`）、`notice`（`content`）、`error`（`content`）、`done`。

## Web 功能

- 多轮会话上下文，支持清空会话
- 按节点顺序流式展示 AI 回复、Bash 命令与实时输出
- 右侧 LangGraph 拓扑面板：当前节点高亮、步数、工具调用计数
- 保留原始 `nanocode.py` CLI 交互方式（`/c` 清空、`/q` 退出）

## 安全提示

该应用允许模型执行 Shell 命令，API Key 通过环境变量读取。请仅在本地受信任环境运行，不要将服务直接暴露到公网，也不要将真实密钥提交到仓库。
