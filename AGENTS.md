# AGENTS.md — 协作约定

本项目所有命令一律在 **PowerShell (pwsh)** 中执行，**不要用 cmd.exe**（不要写 cd /d、dir /b、type 这类 cmd 专有写法）。

## 固定信息

| 项         | 值                                                          |
| ---------- | ----------------------------------------------------------- |
| 项目目录   | D:\Study\AI_LLM_DEV\Projects\nanocode                       |
| 虚拟环境   | D:\Study\AI_LLM_DEV\Projects\nanocode\.venv                 |
| 依赖与命令 | 一律 uv（uv sync / uv add / uv run），不要裸 pip、裸 python |
| Shell      | pwsh 7+，调用形式：pwsh -NoLogo -NoProfile -Command ...     |

## 命令模板

```powershell
Set-Location D:\Study\AI_LLM_DEV\Projects\nanocode    # 每个会话第一件事

uv sync                                              # 安装 / 同步依赖到 .venv
uv add <package>                                     # 新增依赖

uv run uvicorn web_server:app --host 127.0.0.1 --port 8001 --reload   # Web → http://127.0.0.1:8001
uv run python nanocode.py                                    # CLI
uv run python nanocode.py web                                # Web（随机端口 + 自动开浏览器）

uv run python -m compileall -q nanocode.py web_server.py nanocode_core   # 语法检查

Set-Location D:\Study\AI_LLM_DEV\Projects\nanocode\frontend
npm run build                                                # 前端构建（产物 frontend/dist，由后端托管）
```

## 环境变量

```powershell
$env:DEEPSEEK_API_KEY = 你的 DeepSeek API Key
$env:MODEL = deepseek-chat      # 可选，默认 deepseek-flash
```

## 注意事项

- .venv 由 uv 管理，不要再手工 conda activate，也不要另建环境。
- pwsh 7+ 支持 && 与 ||；连通多条命令不要用 cmd 的 & 写法。
- 中文文本统一 UTF-8：Set-Content -Encoding utf8、Get-Content -Encoding utf8。
- 改依赖走 uv add，pyproject.toml 与 uv.lock 是唯一真源；requirements.txt 仅作兜底，改动后手工同步。
- pyproject.toml 里 [tool.uv] package = false（不做成可安装包），所以用 uv run python nanocode.py，不要指望 nanocode 命令。
- 后端实现按包组织在 nanocode_core/（agent / api / storage / jobs / common），nanocode.py、web_server.py 只是入口。
- 前端在 frontend/（Vite + React + TS）；改过前端后需在 frontend 下 npm run build，生成 frontend/dist 由后端托管（dist 已 gitignore）。
- 所有生成数据都放在项目根目录的 data/（例如 data/nanocode.db、data/config.json），不写到项目目录之外；data/ 下的运行数据已在 .gitignore 中忽略。
- Skills 只扫描项目内目录：`data/skills/`（项目级）与 `<工作区>/.nanocode/skills/`（工作区级），不引入 `~/` 下的技能目录；每个技能一个目录 + `SKILL.md`（frontmatter 含 `name`/`description`）。
- 单元测试：`uv run python -m unittest discover -s tests -v`（覆盖 Skills、输入补全 IME/光标、CodeDock 端点、自进化安全、checkpoint 清理、人工审批开关同步/实时读库/恢复重触发/只读工具区分/子代理 fail-closed，以及 verify 质量门禁与独立验收、subagent 边界、回滚冲突、MCP 超时/清理、/review、lessons、fork；临时目录建在项目 data/ 内并清理）。
- 工程能力：`verify.toml`/`pyproject.toml [tool.nanocode.verify]` 配置质量门禁；普通模式独立验收 `uv run python -m nanocode_core.agent.verify [--with-ui] [--json]` 或会话 `/verify [--with-ui]`（失败摘要回传模型同轮续修，不 commit/不回滚，自进化链独立）；MCP 配置固定在项目根 `.nanocode/mcp.json`（仅 stdio，不读用户主目录）；回滚快照存现有 SQLite；`/review` 只读审查未提交 git diff。
- 人工审批：`APPROVAL_TOOLS` 仅 `bash/write/edit/job_start`（+MCP 动态工具），`glob/read/grep` 等只读工具按约定永不审批；审批判断统一走 `common.runtime.should_request_approval()` 并实时读取 `sessions.approval_required`，子代理内审批工具 fail-closed。
- 交付验收：`uv run python -m nanocode_core.agent.acceptance --with-ui --json`（后端 Web 冒烟 + 模拟模型场景冒烟 + 前端 SSR/模拟 fetch/构建产物冒烟；无真实浏览器 E2E，因项目未安装 Playwright/jsdom；mock LLM 不代表真实模型调用）。
- 前端 CodeDock / UsageStats 均走懒加载（`frontend/src/components/CodeDock.tsx` + `useCodePanel.ts`、`UsageStats.tsx`），高亮复用 `utils/highlight.ts`（highlight.js）；输入补全在 `useInputCompletion.ts` + 后端 `/api/completion`；不新增 npm/Python 依赖，不引入 LSP / 图表库（统计图表用纯 SVG）。
- 上下文窗口默认 1M tokens，可用环境变量 `NANOCODE_CONTEXT_WINDOW` 覆盖（正整数）；单轮输入预算可用 `NANOCODE_MAX_INPUT_TOKENS` 覆盖；大工具输出外部化到项目 `data/scratch/<session>/`（会话删除清理），微压缩/压缩阈值等常量在 `settings.py`（`TOOL_OUTPUT_OFFLOAD_CHARS`、`MICROCOMPACT_KEEP_TOOL_RESULTS`、`AUTO_COMPACT_RATIO`、`SOFT_COMPACT_RATIO`、`KEEP_RECENT_TURNS`）。
- Token 用量持久化/统计：Token 数只取 LLM API 返回的 usage 原始字段（禁止本地字符估算）；所有模型调用（主 Agent/Review/Verify `llm_call`、摘要、subagent、输入补全）统一走 `agent/usage.py` 的 `stream_with_usage` / `invoke_with_usage` 包装（`call_type`: `chat`/`title`/`input_completion`/`compact`/`subagent`/`review`/`verify`/`other`），`chat_model` 开启 `stream_usage=True` 以在流式请求带 `stream_options={"include_usage": true}`；DeepSeek 的 `completion_tokens_details.reasoning_tokens` 已包含在 `completion_tokens` 内（不重复加，单独存 `reasoning_tokens`），独立返回的 reasoning 字段合并进输出与费用；每次调用写 SQLite `token_usage`（含 `status`: `complete`/`incomplete`/`unknown`，中止/断流记 incomplete + 已获取部分，缺 usage 记 unknown，不静默伪装完整计费；含 `call_type` 与 `reasoning_tokens`）；输入补全请求带 `session_id` 归属统计；定价/高峰判定集中在 `nanocode_core/pricing.py`（可用 `NANOCODE_PRICING_JSON`/`NANOCODE_PRICING_HOLIDAYS` 覆盖；费用为本地估算，最终以 DeepSeek 控制台账单为准）；统计接口在 `api/routes_usage.py`（`/api/usage/stats|summary|recent`，均支持 `session_id` 过滤，summary 区分 main/aux 调用）；写库/查询失败静默降级为空或 0；测试用内存 SQLite 隔离，不向 `data/nanocode.db` 写测试数据。
- 每次改完代码至少跑：uv sync + uv run python -m compileall -q nanocode.py web_server.py nanocode_core。
- 提交前跑一遍语法检查（前端改动还要 npm run build），并确认工作区没有临时文件。
