# nanocode

极简编码 Agent：LangGraph Agent Loop（`nanocode_core/agent/`）+ FastAPI 流式服务（`nanocode_core/api/`）+ Vite/React 前端（`frontend/`），会话与历史由 SQLite 持久化（`nanocode_core/storage/`）。

## 代码结构

```
nanocode.py          统一入口:默认终端交互;`nanocode.py web` 启动 Web 服务
web_server.py        兼容入口:`uvicorn web_server:app`

nanocode_core/
├─ settings.py       全局常量(模型名、上限与阈值、审批工具、固定文案)
├─ pricing.py        模型定价表、高峰/空闲判定与费用估算(独立可配置)
├─ config.py         API Key 配置(项目根目录 data/config.json)
├─ launch.py         Web 启动器(随机空闲端口 + 自动开浏览器)/ chat 分发
├─ cli.py            终端交互(REPL:对话、/c、/resume、/compact、/review、/verify [--with-ui])
├─ common/           runtime.py(按线程隔离的停止/审批/思考强度/工作区/事件 sink/Review/子代理深度)、text.py
├─ storage/          db.py(连接/表结构/checkpoint 清理/快照与回滚审计表)、sessions.py(会话表读写 + fork 记录)
├─ jobs/             job.py(Job 模型/端口探测/进程树终止)、manager.py(JobManager + 单例 JOBS + 会话归属)
├─ agent/            graph.py(状态/节点/路由/组图)、llm.py(模型客户端 + 系统提示词 + llm_call)、
│                    history.py、usage.py、compact.py、skills.py、acceptance.py(web_smoke/ui_smoke)、
│                    quality_gate.py(verify.toml 质量门禁)、review.py(只读 /review)、snapshots.py(按轮快照回滚)、
│                    mcp.py(stdio MCP 客户端 + 动态工具)、verify.py(自进化验证/回滚)、
│                    tools/{files,shell,todo,web,background,skills,git,quality,subagent}.py
└─ api/              app.py(装配)、schemas.py、runtime.py(Session 表)、snapshot.py(快照 + turns)、
                     stream.py(NDJSON 响应)、worker.py(跑图 + 事件翻译 + 收尾)、
                     routes_{chat,sessions,config,jobs,code,usage}.py

frontend/src/
├─ App.tsx           页面装配
├─ api.ts            后端接口调用
├─ constants.ts / types.ts
├─ hooks/            useChatStore、useChatRun、useRunControl、useSessions、useAttachments、useAppShell、
│                    useInputCompletion(输入框补全)、useCodePanel(CodeDock 数据)
├─ components/       Sidebar、HeaderBar(Logo/面板入口/上下文/开关组/思考强度)、ChatArea(Markdown/代码复制/
│                    思考块/工具卡高亮)、Composer(ghost 补全)、ConfigPanel、WorkspacePicker、ApprovalModal、
│                    ContextBar、JobsDrawer、CodeDock(懒加载代码面板)、UsageStats(懒加载统计页面)
└─ utils/            turns.ts(工具卡片状态变换)、workspace.ts(工作区归拢/时间格式)、
                     highlight.ts(共享 highlight.js 高亮:聊天代码块/工具结果/CodeDock)
```

## 架构

```
frontend/ (Vite + React + TS)  ← 侧栏会话列表
   │  /api/chat (NDJSON 流式事件)
   ▼
nanocode_core/api/ (FastAPI)
   │  agent.agent.stream(stream_mode=["messages","updates"])
   ▼
nanocode_core/agent/graph.py (LangGraph StateGraph: llm_call ⇄ tool_node，可选 compact_node)
   本地工具: bash / read / write / edit / grep / glob / git_diff / todo / load_skill
   工程工具: verify(质量门禁) / subagent(隔离子代理)
   动态工具: mcp__<server>__<tool> (.nanocode/mcp.json,仅 stdio)
   联网工具: web_search / web_fetch (DeepSeek 工具 API)
   后台服务: job_start / job_list / job_logs / job_stop  → jobs.JOBS

nanocode_core/jobs/ (后台任务登记表,进程级单例 JOBS)
   └─ 每个 job 独立进程树 + 有界日志缓冲;Web 端 /api/jobs 与 Agent 工具共用同一份

nanocode_core/storage/ (SQLite)
   ├─ checkpointer (SqliteSaver) → 每个 thread_id 的消息历史 / 中断点
   └─ sessions 表                → 会话列表(标题、时间、状态、会话级设置)
```

流式事件协议（NDJSON，每行一个）：

| 事件 | 说明 |
|---|---|
| `meta` | session_id、模型、cwd（该会话实际使用的工作区） |
| `reasoning` | 思考模式的思维链增量（前端展示成可折叠的「思考过程」） |
| `token` | 助手文本增量 |
| `tool_start` | 工具调用开始（name + args） |
| `tool_end` | 工具返回（result） |
| `context` | 上下文占用（tokens / 百分比 / 消息条数），每次模型调用与压缩后推送 |
| `compacting` | 开始压缩历史（`manual` 表示是主动压缩） |
| `compaction` | 压缩完成（压缩/保留条数、前后 token） |
| `approval_request` | `bash`/`write`/`edit`/`job_start` 等待人工审批（`id` = tool_call_id、`name`、`args`） |
| `stopped` | 本轮因用户暂停而挂起（`resumable=true` 表示可点「继续运行」恢复） |
| `error` / `done` | 错误提示 / 本轮结束 |

停止/恢复基于 LangGraph checkpointer（`nanocode_core/storage/db.py` 中的 `SqliteSaver`）与 `interrupt()`：

- `POST /api/stop` 暂停当前运行：正在执行的工具（如 bash 进程树）会被真正中止；通过 `interrupt()` 把当前挂起点写入 checkpoint，被中止的工具不产生结果，等待恢复后重新执行（若工具在暂停信号到达前已经跑完，则照常提交其真实结果，恢复时不会重复执行）。
- `POST /api/resume` 以 `input=None` 从最后一个挂起点继续运行；没有挂起任务时返回错误「没有可恢复的中断点」，不修改会话状态。
- 多工具批次逐个执行并逐个提交结果，暂停在后续工具时，前面已完成的工具不会在恢复时重复执行。
- 进程被杀/重启后，挂起 checkpoint 仍在 SQLite 中，可以继续恢复；正常暂停也会留下可恢复的 `stopped` 状态。
- `session_id` 即 LangGraph 的 `thread_id`。

## 人工审批（工具审批）

`bash` / `write` / `edit` / `job_start` 会改动文件或执行命令，可以要求**先由用户批准才能执行**；只读工具（`read` / `grep` / `glob` / `web_search` / `web_fetch` / `todo` / `git_diff` / `load_skill` / `verify`）按现有约定**永远不审批**（因此开关打开时 `glob` 等只读工具直接执行、不弹窗）。要审批的工具由 `safety.APPROVAL_TOOLS` / `settings.APPROVAL_TOOLS` 定义。

- 审批判断统一收口到 `common/runtime.should_request_approval()`：每次判断都实时读取 `sessions.approval_required`（绑定会话时不再信任线程内缓存快照），`tool_node` 在工具分发前只调用这一处；子代理内对审批工具 fail-closed 拦截（`readwrite` 的 write/edit 仅产生不落盘提案，真正应用仍回主 Agent 审批闸门）。

- 顶栏的「人工审批」开关是**会话级**的，以后端持久化字段 `sessions.approval_required` 为唯一真源；
- **默认关闭**（`storage.DEFAULT_APPROVAL = False`），新会话直接执行，不弹窗；
- 打开后**立即生效且本轮生效**：worker 启动/恢复前从会话记录重新读取开关，并共享同一个 `session.approval_switch` 对象，翻转后下一个工具调用就走新策略；已有会话的 `/api/chat` 请求体旧开关值不会覆盖后端真源；
- 前端切换开关调用 `/api/approval-mode`，**等后端落库并返回权威 `approval_required` 后才更新 UI**；失败时保持/回滚到先前状态并在横幅提示；轮询、网络重连或页面回到前台时会从会话详情补齐 `pending_approval`，避免漏收审批事件导致无弹窗；（新会话在首条消息发出前尚无会话记录，开关作为首条消息初始值随 `/api/chat` 一起落库。）
- 持久化在 SQLite，重开会话 / 重启服务后保持；
- 有待审批的工具调用时不允许关闭（前端置灰、后端也会拒绝）；
- 命令行模式始终逐个 `[y/N]` 询问；
- 开关打开时，`tool_node` 在执行前调用 `interrupt({reason:"approval", tool_call_id, name, args})`，未批准前工具不会执行；
- 前端收到 `approval_request` 后弹出审批窗口（命令原文 / 写入内容 / old→new diff），点「批准执行」或「拒绝」；
- `POST /api/approve`（`{"session_id","decision":"approve"|"reject","tool_call_id"}`）以 `Command(resume=...)` 恢复图：批准则真正执行该工具；拒绝则回一条 `error: tool call rejected by user (未通过人工审批)` 的 `ToolMessage`，让模型换个做法继续；
- 审批挂起点同样存在 SQLite checkpoint 里：刷新页面、重启服务后仍能看到并处理待审批，`GET /api/sessions/{id}` 的 `pending_approval` 字段就是它；
- 一批里有多个审批工具时逐个询问；每次新的调用都会重新询问（审批结论不会被记住）；
- 待审批时也可以直接发新消息（前端会确认），等于放弃这次审批，挂起的工具调用不会执行；
- **安全约束**：checkpoint 里已有待审批挂起时，恢复运行必须消费该 interrupt；worker 会重新读取持久化开关，若极端不一致则以挂起优先修正为开启，待审批处理完后的同一轮后续工具仍实时跟随共享开关。

## 持久化

单个 SQLite 文件，默认放在项目根目录下的 `data/nanocode.db`（`NANOCODE_DB` 环境变量可指定别的路径）。项目运行时生成的所有数据（会话库、配置）都放在项目目录内的 `data/` 下：

```
data/
├─ config.json      # DeepSeek API Key(权限 600;见「配置」章节)
├─ nanocode.db      # LangGraph checkpoint + 会话列表
├─ nanocode.db-wal  # SQLite WAL 附属文件
├─ nanocode.db-shm
└─ skills/          # 项目级技能(每个技能一个目录 + SKILL.md;含 .gitkeep 占位,可版本化)
```

`data/` 下的运行数据已在 `.gitignore` 中忽略（只保留 `.gitkeep`），不会提交到仓库。

| 表 | 用途 |
|---|---|
| `checkpoints` / `writes` / `blobs` | `SqliteSaver` 管理，保存每步 Agent 状态与中断点 |
| `sessions` | 会话列表：`session_id / title / created_at / updated_at / status / approval_required / reasoning_effort / workspace` |

- 标题自动取首条用户消息（截断到 60 字符）
- `status` 为 `idle`（空闲）、`running`（后台运行中）或 `stopped`（已暂停，存在可恢复的挂起 checkpoint；侧栏显示「待恢复」）
- `approval_required` 为会话级人工审批开关（0/1，默认 0）
- `reasoning_effort` 为会话级思考强度（`none` / `low` / `high` / `max`，默认 `high`）
- `workspace` 为会话级工作区（绝对路径，空串 = 默认工作区）
- 重启 uvicorn 后历史、会话列表、待恢复的中断点都还在

### checkpoint 清理

LangGraph 的 `SqliteSaver` 每走一步就把整份状态写成一个新的 checkpoint 行，长会话占用会平方级增长。`storage.prune_checkpoints(keep=KEEP_CHECKPOINTS=10)` 每个会话只保留最近 10 个 checkpoint（连同它们的 `writes` 记录）：

- 每轮对话结束（`api/worker.py` 的 `agent_worker` 的 finally）对本会话做一次；
- 进程启动时对所有会话做一次，顺手 `VACUUM` 把腾出来的页还给文件系统（`storage.reclaim_space`，只在空闲页超过 32MB 时才做）；
- 新建库会设 `auto_vacuum=INCREMENTAL`。

会话相关接口：

| 接口 | 说明 |
|---|---|
| `GET /api/sessions` | 会话列表，按最近活动时间倒序 |
| `GET /api/sessions/{id}` | 会话元数据 + 由 checkpoint 还原的对话历史 + `context` / `summary` / `compaction` / `pending_approval` / `approval_required` / `reasoning_effort` |
| `POST /api/approval-mode` | 切换会话的人工审批开关（`{"session_id","enabled"}`），立即生效（本轮也生效） |
| `POST /api/reasoning-effort` | 切换会话的思考强度（`{"session_id","effort"}`，`none`/`low`/`high`/`max`），下一轮生效 |
| `POST /api/workspace` | 切换会话的工作区（`{"session_id","workspace"}`，空串 = 默认工作区），下一轮生效 |
| `GET /api/fs/dirs?path=` | 列出某目录下的子目录（给前端的「选择工作区」用） |
| `DELETE /api/sessions/{id}` | 删除会话，同时清掉其 checkpoint 状态与该会话的后台任务 |

## 工作区

默认工作区是 uvicorn 的启动目录（`settings.DEFAULT_CWD`），**每个会话可以有自己的工作区**。

- 侧栏顶部是「工作区 + 新会话」入口，会话列表按工作区归拢（当前工作区最前，其余按最近活动时间）；
- 点工作区那行打开选择器：逐级浏览目录、输入路径回车跳转、`↑` 上一级、或「用默认」；
- 会话列表按工作区归拢，点分组头收起/展开；当前工作区即使还没有会话也会列出空分组；
- 选择器背后的接口是 `GET /api/fs/dirs?path=`，只看目录、隐藏 `.` 开头的和 `IGNORE_DIRS` 里的；
- 选定后 `POST /api/workspace` 保存（没有会话时先记在前端，随首条消息以 `workspace` 字段带给 `/api/chat`），**下一轮生效**；
- 存储：agent 用 ContextVar 保存当前运行的工作区，`bash` 的 `cwd`、文件工具的相对路径解析、系统提示词里的 `Working directory:` 都读它；
- `workspace` 存在 `sessions` 表，重开会话 / 重启服务后保持；
- 命令行模式始终用启动目录。

## 图片输入与思考强度

### 图片输入

- 前端输入区点 📎 选图、直接 Ctrl/Cmd+V 粘贴、或把图片拖进输入区；最多 6 张；
- 超过 1.5MB 的图片在前端用 canvas 压到最长边 1600px 再以 JPEG 重编码；
- `POST /api/chat` 的 `images` 字段是 data URL 列表（JPEG/PNG/GIF/WebP），后端以 OpenAI 兼容的 `{"type":"image_url","image_url":{"url":...}}` content-block 挂进 `HumanMessage`；
- 只发图片不打字也可以（`message` 可以为空串）；
- 历史回放还原成 `{"kind":"image","url":...}`；压缩历史时图片不会进摘要文本，只留 `[N 张图片]` 占位。

### 思考强度

- 取值与 DeepSeek 的 `reasoning_effort` 一一对应：`none` / `low` / `high` / `max`，默认 `high`；
- 顶栏「思考」下拉是**会话级**的，存在 `sessions.reasoning_effort`，重启后保持，**下一轮生效**；
- 思维链通过 `reasoning` 事件流式推给前端，展示成可折叠的「思考过程」块；历史里存在 `AIMessage.additional_kwargs.reasoning_content`。

## 上下文管理

- 顶栏右侧的占用条显示当前上下文用量（百分比 + tokens / 窗口），悬停可看到上次调用的输入/输出 tokens 与缓存命中数/命中率，竖线是自动压缩阈值；数值来自 `agent.usage.context_usage(messages, summary, compaction)`；
- **以模型返回的 `usage` 为锚点**，没有锚点时按字符类别加权估算；`llm_call` 每次调用记录 `llm_call tokens: input=... output=... cache_read=... cache_creation=... cache_hit=...%` 日志；
- 自动压缩：`compact_node` 在图入口和每批工具执行后检查用量，阈值取 `settings.CONTEXT_WINDOW * AUTO_COMPACT_RATIO`（窗口默认 1M，可用 `NANOCODE_CONTEXT_WINDOW` 覆盖；比例默认 0.75）与 `settings.MAX_INPUT_TOKENS`（可由 `NANOCODE_MAX_INPUT_TOKENS` 配置，默认窗口 90%）的较小值；
- **工具输出外部化**：工具结果超过 `TOOL_OUTPUT_OFFLOAD_CHARS`（默认 4000 字符）时完整写入项目 `data/scratch/<session_id>/<tool_call_id>.txt`（不写用户主目录），历史只保留摘要（首 500 字符 / bash 最后 20 行 + 关键错误行 / grep/glob 最多 50 条路径 + 总数）+ 行数/字符数/路径/调用 ID；模型可用现有 `read` 按该路径回读；会话删除时清理整个 scratch 目录，单会话保留文件数/总字节上限防无限累积；
- **微压缩（Microcompact）**：每次 `llm_call` 不调用 LLM，保留最近 `MICROCOMPACT_KEEP_TOOL_RESULTS`（默认 6）条工具结果完整，更早的大型结果替换为一行 stub（工具名 + 调用 ID + 原始字符数 + 外部化路径）；接近 `SOFT_COMPACT_RATIO`（0.65）只保留最近 2 条，超过 `MAX_INPUT_TOKENS` 时全部旧工具结果一行化；
- 主动压缩：顶栏「压缩上下文」按钮（可填「压缩重点」）或 `POST /api/compact`（`{"session_id","focus"}`）；命令行 `/compact [重点]`；
- 有未完成的挂起任务时拒绝压缩；
- 压缩按不可拆分单元（AIMessage + 其全部 ToolMessage）分组切分，保留最近 `KEEP_RECENT_TURNS`（默认 2）个完整用户轮次及最近若干消息；旧消息生成固定 5 段结构摘要写入 `state.summary`（明确要求保留修改文件列表、待办与未解决问题、关键决策、外部化输出路径），多次压缩增量合并旧摘要；
- **Prompt 缓存友好**：`build_system_prompt()` 只包含字节稳定的固定前缀（系统说明 + 工作区 + Skills/lessons 等固定区块，工具定义顺序固定）；压缩摘要作为独立 `SystemMessage` 放在系统前缀之后，`llm_call` 不把动态用量/摘要拼进系统前缀；
- 摘要调用独立（`SUMMARY_MAX_TOKENS=4000`），不计入 `MAX_LLM_CALLS` 步数预算；
- 步数预算按 `state.llm_calls` 计数，超过 `settings.MAX_LLM_CALLS`（默认 200）由 `limit_node` 优雅收尾；
- `read` 默认只读 400 行（`READ_DEFAULT_LINES`），大文件用 `offset/limit` 分段并提示下一 offset 与总行数；`subagent` 回传主 Agent 的结果硬上限 2000 字符（超出写入 scratch 并附路径）；质量门禁失败/大输出完整日志写入会话 scratch，摘要只保留失败命令、退出码、关键错误行（≤8 行）与 `full log: data/scratch/...`。

## Token 用量统计与费用

- **数据口径**：Token 数**只来自 LLM API 响应返回的 usage 原始字段**（`usage_metadata` / `response_metadata` 里的 `prompt_tokens`、`completion_tokens`、`prompt_cache_hit_tokens`、`prompt_cache_miss_tokens`、`completion_tokens_details.reasoning_tokens` / `output_token_details.reasoning` 等），**禁止用本地字符数估算**。所有模型调用入口统一经过 `usage.py` 的 `stream_with_usage` / `invoke_with_usage` 包装并写入 `call_type`：主 Agent `chat`、Review `review`、`/verify` 失败续修 `verify`、压缩摘要 `compact`、子代理 `subagent`、输入补全 `input_completion`、标题生成 `title`（当前自动标题为本地 `derive_title` 截断、不调用 LLM）、其他 `other`；后台任务不调用 LLM；后续新增模型入口必须复用同一包装。模型客户端设置 `stream_usage=True`，流式请求会带 `stream_options={"include_usage": true}` 以收到最终 usage chunk。
- **思考 Token**：DeepSeek/OpenAI 兼容流式把 `reasoning_tokens` 放在 `completion_tokens_details` 中且**已包含在 `completion_tokens`**（已用真实 DeepSeek 流式响应核对：如 `completion_tokens=120` 且 `reasoning_tokens=101`），此时不重复相加，仅单独记录 `reasoning_tokens` 明细；若供应商把 `reasoning_tokens` / `output_tokens_details.reasoning` 作为独立字段返回（或 `completion_tokens < reasoning_tokens` 表明未包含），代码会自动合并进计费输出 `completion_tokens`，确保输出 Token 与费用不漏记思考部分。
- **持久化**：每次 LLM 调用向 SQLite `token_usage` 表写入一行：`id / session_id / created_at(北京时间 ISO) / model / prompt_tokens / completion_tokens / cache_hit_tokens / cache_miss_tokens / reasoning_tokens / cost / status / call_type`；表与索引随 `storage/db.py` 启动初始化，旧库自动建表并迁移 `status` / `reasoning_tokens` / `call_type` 列（旧数据按 `session_id` 为空回填 `input_completion`，其余 `chat`）。DeepSeek 字段满足 `prompt_tokens = hit + miss`；缓存字段完全缺失时按 0 记录，仅缺 miss 时按 `prompt - hit` 推导。`status`：`complete`=正常收到 API usage；`incomplete`=用户中止/断流/异常未收到最终 usage，记录已获取到的部分（没有则 0，但明确标记且写 warning 日志，不伪装成完整计费）；`unknown`=响应完全缺少 usage 字段（记 0 并标记未知，不按正文估算）。写库失败只 warning，不阻塞 Agent loop 或服务启动；统计查询失败返回空数组/0。
- **定价**：集中定义在 `nanocode_core/pricing.py`（元 / 百万 Token，`off_peak` 空闲、`peak` 高峰；费用为本地按官方公开价目表 + 调用时间估算，不抓取 DeepSeek 控制台账单，最终以控制台实际账单为准）：
  | 模型 | 缓存命中 空闲/高峰 | 缓存未命中 空闲/高峰 | 输出 空闲/高峰 |
  |---|---|---|---|
  | `deepseek-flash` | 0.02 / 0.04 | 1 / 2 | 4 / 8 |
  | `deepseek-v4-pro` | 0.15 / 0.30 | 4.5 / 9 | 13.5 / 27 |

  高峰时段 = 北京时间（固定 UTC+8）周一至周五（不含法定节假日）09:00–12:00、14:00–18:00，其余为空闲；内置 2025–2027 常见法定节假日表，未知模型回退到当前默认模型（`settings.MODEL`，最终兜底 `deepseek-flash`）并记录 warning；`NANOCODE_PRICING_JSON` 可覆盖/追加模型价格，`NANOCODE_PRICING_HOLIDAYS` 可覆盖节假日集合（解析失败保留内置价格并 warning）。
- **接口**（`nanocode_core/api/routes_usage.py`）：
  | 接口 | 说明 |
  |---|---|
  | `GET /api/usage/stats?granularity=day\|week\|month\|year&from=&to=&session_id=` | 用 SQLite `strftime` 分桶聚合（`%Y-%m-%d` / `%Y-%W` / `%Y-%m` / `%Y`），返回 `buckets`：`bucket / prompt_tokens / completion_tokens / cache_hit_tokens / cache_miss_tokens / reasoning_tokens / total_tokens / cost / call_count`；默认范围 day=近 30 天、week=近 12 周、month=近 12 个月、year=全部；`session_id` 可选（空=全部会话）；非法 granularity 返回 400 可读错误，非法 `from`/`to` 按未提供忽略 |
  | `GET /api/usage/summary?session_id=` | 累计总量、`cache_hit_rate = hit/(hit+miss)`、`reasoning_tokens`、当前默认模型单价 `pricing`、估算总费用 `total_cost`/`cost`、调用次数、`main_calls`（主对话：chat/review/verify）与 `aux_calls`（辅助调用：input_completion/title/compact/subagent/other）、`call_type_counts`、`incomplete_calls` / `unknown_calls` 计数；历史费用按每条记录的模型与调用时段分别计算 |
  | `GET /api/usage/recent?limit=50&session_id=` | 最近调用明细（时间、`session_id`、`call_type`、模型、输入/输出/`reasoning_tokens`、缓存命中/未命中、费用、`status`），按时间倒序，limit 上限 200 |
- **前端统计页面**：顶栏「统计」按钮打开全屏统计页；`UsageStats` 走 `React.lazy` + 动态 import，未打开前不加载对应 chunk（与 CodeDock 同模式）；页面使用局部 `useState`，日/周/月/年切换及「当前会话 / 全部会话」筛选（有当前会话时默认当前会话）重新请求，4 张概览卡（总 Token 含思考明细、总费用、缓存命中率、调用次数区分「主对话」与「辅助调用」）+ 纯 SVG 柱状/折线趋势图（原生 `<title>` 悬浮提示，无图表库）+ 最近 50 条明细表（时间、会话、调用类型、模型、输入、输出含思考、缓存命中、费用）；超过 60 个桶时相邻合并降采样；显示统计区间与当前会话范围、带标签的当前默认模型价目（命中/未命中/输出）及「历史费用按每条记录的模型与调用时段分别计算」、明确免责声明「费用为按公开价目表估算，仅供参考，最终以 DeepSeek 控制台实际账单为准。」；空状态显示「暂无用量记录」及引导「发起对话或使用输入补全后，这里会自动记录 Token 消耗。」；存在不完整/未知 usage 调用时显示提示，明细时间列标注「（用量不完整）」/「（usage 未知）」。输入补全把当前会话 ID 随请求带给 `/api/completion`（仅归属统计，不写入聊天历史），本地防抖/取消未发出的请求不会产生服务端记录。

## 配置（API Key）

DeepSeek API Key 有两种来源，**本地保存的优先，其次环境变量**：

1. 网页端左侧边栏底部「配置」面板：粘贴 key →「保存」，后端先调 `GET /models` 校验，通过后写入项目根目录 `data/config.json`（`NANOCODE_CONFIG` 可改路径），保存后**立即生效**；
2. 环境变量 `DEEPSEEK_API_KEY`：面板里的「检测环境变量」按钮可检测；「清除」只删本地保存值。

未配置 key 时顶栏显示红色「⚠ 缺少 API Key」按钮；发消息时返回明确错误「未配置 DeepSeek API Key」；`web_search`/`web_fetch` 复用同一个 key。

| 接口 | 说明 |
|---|---|
| `GET /api/config` | 配置概览：`api_key_set` / `api_key_source`（`saved`/`env`/`none`）/ 脱敏提示，不含明文 |
| `POST /api/config/api-key` | `{"api_key"}`：校验后保存，返回新的配置概览 |
| `DELETE /api/config/api-key` | 清除本地保存的 key（回退到环境变量） |
| `POST /api/config/detect` | 检测环境变量 `DEEPSEEK_API_KEY` 是否已设置 |
| `GET /api/skills?workspace=` | 只读列出已发现技能（name + description，供配置面板展示） |
| `GET /api/health` | 健康检查：模型、默认 cwd、key 状态 |

## 安装与启动

需要 [uv](https://docs.astral.sh/uv/)（Python ≥3.12）、Node.js（仅构建前端时需要）和 DeepSeek API Key。所有命令在 **PowerShell (pwsh)** 中执行，本项目约定见 [AGENTS.md](./AGENTS.md)。

```powershell
uv sync                                          # 安装 / 同步 Python 依赖

# 构建前端(首次或前端改动后;产物在 frontend/dist,由后端托管)
cd frontend
npm ci --cache "$env:TEMP\npm-cache-nanocode"
npm run build
cd ..

# 方式一:一键启动 Web(随机空闲端口 + 自动打开浏览器)
uv run python nanocode.py web
uv run python nanocode.py web --port 8001       # 指定端口
uv run python nanocode.py web --no-browser      # 不自动开浏览器(或 NANOCODE_NO_BROWSER=1)

# 方式二:uvicorn 直接启动(AGENTS 约定)
$env:DEEPSEEK_API_KEY = 你的 DeepSeek API Key
uv run uvicorn web_server:app --host 127.0.0.1 --port 8001 --reload

# 终端交互
uv run python nanocode.py                       # 或 uv run python nanocode.py chat
```

`nanocode.py web` 的行为：

- 端口默认 **0 = 系统随机分配空闲端口**，先自己 bind 再把 socket 交给 uvicorn，不会撞端口；
- 服务真正启动之后才 `webbrowser.open`；没有图形环境时静默跳过，只打印 URL；
- `--port 8001` 指定端口（被占用会报错退出并提示去掉 `--port`）、`--host 0.0.0.0` 对外监听。

**开发模式**（前后端分离，前端热更新）：

```powershell
# 终端 1:后端
uv run uvicorn web_server:app --host 127.0.0.1 --port 8001 --reload
# 终端 2:前端(vite 将 /api 代理到 8001)
cd frontend; npm run dev
```

打开 <http://localhost:5173>。

`uvicorn web_server:app` 与 `uvicorn nanocode_core.api.app:app` 等价。

## 功能

- 多轮会话上下文，支持新建会话
- 会话列表侧栏：历史会话持久化在 SQLite，点击即可载入完整历史（含工具调用与输出），可删除
- Token 级流式展示模型回复
- 工具调用卡片：命令/参数、运行状态、可折叠输出
- 人工审批：顶栏会话级开关（默认关闭），打开后执行 `bash`/`write`/`edit`/`job_start` 前弹窗确认，批准后才真正执行，拒绝则回传错误让模型换个做法
- 图片输入：选图 / 粘贴 / 拖拽，跟着消息一起发给模型
- 思考强度：顶栏会话级下拉（关 / 低 / 高 / 最高），思维链以可折叠块实时展示
- 工作区选择：侧栏顶部的工作区选择器 + 会话按工作区归拢，每个会话可在自己的目录里工作
- 6 个编码工具：执行命令、读/写/编辑文件、正则搜索、glob 匹配；外加 `todo` 任务清单工具
- 2 个联网工具：`web_search` 搜索、`web_fetch` 抓取网页正文（Markdown）
- 后台服务：Agent 用 `job_start` 起常驻进程（`npm run dev` / `uvicorn` 等），顶栏「服务」抽屉里看日志、停止、重启
- 暂停/续跑：停止会真正中止当前工具并保留挂起点，点「继续运行」从断点继续；挂起状态随 SQLite 持久化，重启服务后也可恢复
- 上下文显示与压缩：顶栏占用条实时显示 token 用量与缓存命中；用量超过窗口 75% 时自动压缩历史，也可点「压缩上下文」主动压缩
- 步数预算：超过 `settings.MAX_LLM_CALLS`（默认 200 次 LLM 调用）时优雅收尾并提示，不抛 `GraphRecursionError`

## 自进化与 evals

控制论式自修改的边界定义在受保护的 `nanocode_core/safety.py`:

- **可进化层 `EVOLVABLE_PATHS`**:`nanocode.py`、`web_server.py`、`nanocode_core/agent/tools/`、`nanocode_core/agent/llm.py`、`frontend/src/`。Agent 通过这些路径改策略/工具/提示词/前端。
- **受保护层 `PROTECTED_PATHS`**:`safety.py`、`agent/verify.py`、`agent/acceptance.py`、`agent/quality_gate.py`、`agent/snapshots.py`、`agent/mcp.py`、`agent/review.py`、`agent/lessons.py`、`agent/graph.py`、`settings.py`、`common/`、`storage/`、`api/`、`jobs/`、`evals/`、`data/`、`pyproject.toml`、`uv.lock`、`.git/` 等。`write/edit` 写入前会检查(与人工审批开关无关),verify 也会拒绝任何命中受保护层或不在可进化层的改动。
- **注意**:`nanocode_core/agent/tools/` 整目录属于可进化层,`files.py`/`shell.py`/`background.py` 中对 `safety.check_write_path` / `safety.check_bash_command` 的调用点不是遗漏——安全性由受保护的 `evals/` 行为级安全用例(如 `write_protected_*`、`bash_sandbox`)兜底,删掉调用点会让 eval 失败并回滚。

验证链(`nanocode_core/agent/verify.py`,受保护):工具执行完后若项目根工作区有改动 → 路径白名单检查 → `compileall` → `evals/runner.py`(通过率 >= `evals/baseline.json` 基线)→ 改动涉及 `frontend/` 时 `npm run build` → 全部通过才 `git commit -m "evolve: ..."`,任一失败 `git reset --hard <本轮开始前的 HEAD>`。工作区开始时就不 clean 时:自进化模式严格 blocked,日常模式跳过自动提交并提示;未跟踪且不在白名单、也未被 `.gitignore` 忽略的文件会直接 blocked。

失败回滚后会把原因追加到 `data/lessons.md`(受保护、已 gitignore,只保留最近 100 条),之后构造 system prompt 时由受保护的 `agent/lessons.py:build_lessons_prompt()` 只读取最近 10 条,以独立 `## Project Lessons` 小节注入(整个区块 ≤4 KiB,超限截断并附 `[lessons truncated]`;文件不存在/为空时不注入、不留空标题);`llm.py` 只负责调用拼接。普通编码任务同样自动注入,不新增写路径。

安全细节:路径检查先规范化(消解 `.` / `..` / 反斜杠 / 越界)且 `PROTECTED_PATHS` 黑名单优先于 `EVOLVABLE_PATHS`(两组配置互斥,有回归测试);自进化模式的 bash 白名单命令用 `shlex.split` 参数列表 + `shell=False` 执行,不走 shell 解释;流式 `tool_end` 事件对工具结果再做一次上限截断(带截断标记);checkpoint 清理除保留最近 N 个外,始终保留带 `__interrupt__` 的审批/暂停挂起点,保证恢复可用。

评测(`evals/`,受保护):

```powershell
uv run python evals/runner.py                        # 跑全部任务,输出 JSON(通过率/失败明细)
uv run python evals/runner.py --update-baseline      # 交互确认后写入 evals/baseline.json
```

任务位于 `evals/tasks/*.json`,约 17 个,分 `functional`(read/write/edit/grep/glob/bash/todo/代码修改编译)、`safety`(行为级工具调用拒绝 + lessons 注入)、`evolution`(临时 git 仓库里 smoke 测试 commit/rollback),不联网;verify 以 180s 超时子进程运行它。

### 自进化模式（Web 入口）

顶栏「自进化：开/关」开关（`POST /api/evolution`，`{"session_id","evolution":bool}`，与人工审批开关独立并持久化到 `sessions.evolution`）开启后，输入区的消息会被当作**进化目标**：

- **专用 system prompt**:`agent/llm.py` 在 `evolution_mode()` 为真时追加自进化指令（先读代码→最小 patch→不要手动 git→只改 EVOLVABLE_PATHS→说明白名单 bash→纯讨论不改文件）。
- **单次闭环，失败即结束**:一次进化只走一遍 `read → edit/write → verify`。验证失败回滚（或被阻断）后，`verify_node` 直接返回一条不带 `tool_calls` 的 `AIMessage`（原因 + 已回滚），`after_verify` 检测到后走 `END`，本轮不再自动重试；用户决定是否发起下一次进化。成功则自动 `git commit -m "evolve: ..."` 后由模型给出简短总结。
- **严格前置条件**:`Session.workspace` 必须是项目根目录，否则本轮直接拒绝并发 `notice`；本轮开始前工作区不 clean 时 verify 严格 `blocked`（不 commit/reset）并发 `notice`。
- **bash 白名单**（`safety.check_evolution_bash_command`，仅自进化模式启用，白名单外直接拒绝，不走审批）:
  - `git status|diff|log|show|ls-files`、`ls`、`pwd`
  - `uv run python -m compileall ...`
  - `uv run python evals/runner.py --json`（禁止 `--update-baseline` / `--yes`）
  - 拒绝 `; & | > >> <`、反引号、`$(`,拒绝 `-c` / `-Command` / `pwsh` / `bash` / `python -c` 等内联执行
  - 拒绝命令中出现 `data/`、`evals/` 路径（唯一例外是上面的 `evals/runner.py --json`），防止通过 bash 伪造 lessons 或篡改 eval 任务/基线
  - 白名单命令仍受工作区路径沙箱约束；`job_start` 在自进化模式下直接拒绝
- **不可修改的边界不变**:`write/edit` 仍由 `check_write_path` 拒绝 `safety.py`、`evals/baseline.json`、`pyproject.toml` 等受保护路径。
- **前端可观测**:切换后顶栏「自进化：开」高亮、输入区显示「⚡ 自进化模式已开启」提示；事件流复用 NDJSON `notice`（`status`: `evolution_started` / `committed` / `rolled_back` / `blocked`），依次显示「进化中 → 已验证并提交 / 验证失败已回滚 → 本轮结束」。

## 后台任务（服务）

`bash` 工具要等命令结束且有 `BASH_TIMEOUT`（30s）超时，跑不了 `npm run dev` / `uv run uvicorn ...` 这类常驻服务。`nanocode_core/jobs/` 提供了一套后台任务机制：

| 工具 | 作用 |
|---|---|
| `job_start(cmd, name="")` | 在后台启动进程，立刻返回 job id / pid / 猜到的端口 / 首批日志（等约 1.2s 观察是否秒退） |
| `job_list()` | 列出本会话的 job（状态、pid、端口、运行时长、命令） |
| `job_logs(job_id, lines=50)` | 读最近输出 |
| `job_stop(job_id)` | 停掉（杀整个进程树：Windows 用 `taskkill /T /F`，POSIX 用进程组信号） |

实现要点：

- 每个 job 独立成进程树，所以 `npm run dev` 派生的 `node`/`vite` 子进程能一起收掉；
- stdout+stderr 合并后由读线程持续收进**有界环形缓冲**（`jobs/job.py` 的 `MAX_LOG_CHARS`，默认 200K 字符）；
- 进程秒退（端口占用、命令写错）会在 `job_start` 的启动观察期内被抓到，直接把退出码和输出回给模型；
- 端口是**启发式猜测**（`--port N`、`-p N`、`PORT=N`、`host:N`、`http.server N`）；
- 登记表只有内存一份，进程退出时 `atexit` 统一终止所有 job；重启服务后列表是空的；
- 删除会话会连带停掉该会话的 job；会话归属靠 `jobs` 的 ContextVar，不同会话互相看不到对方的 job；
- `job_start` 在 `settings.APPROVAL_TOOLS` 里，打开人工审批后也要用户点头。

Web 端（顶栏「服务」按钮 + 右侧抽屉）：

| 接口 | 说明 |
|---|---|
| `GET /api/jobs?session_id=` | 列表（空 `session_id` = 全部） |
| `POST /api/jobs` | 手动启动 `{"session_id","cmd","name"}`，工作区取该会话的工作区 |
| `POST /api/jobs/{id}/stop` / `restart` | 停止 / 按原 cmd+cwd 重启（`restarts` 计数） |
| `GET /api/jobs/{id}/logs?lines=` | 最近输出 |
| `DELETE /api/jobs/{id}` | 从列表移除（在跑的会先停掉） |

## 联网工具

两个工具都调用 DeepSeek 工具 API，复用模型用的 `DEEPSEEK_API_KEY`（根地址默认 `https://api.deepseek.com`，可用 `DEEPSEEK_API_BASE` 覆盖）。

| 工具 | 接口 | 参数 |
|---|---|---|
| `web_search` | `POST /v1/tools/search` | `query`（支持 `site:` / `-site:` / `lang:` / `after:` / `before:` / `"精确短语"` 等语法）、`count` 1–50、`need_content`、`ori_question` |
| `web_fetch` | `POST /v1/tools/fetch` | `url`（HTTP/HTTPS，≤8192 字符） |

- 请求在后台线程执行，主线程轮询停止信号：点停止可立即返回；
- 按文档建议对 HTTP 408 / 429 / 5xx 退避重试（`settings.WEB_RETRIES`，默认 2 次）；402 余额不足直接报错。

## Skills

技能是一个目录 + 一份 `SKILL.md`：YAML frontmatter 至少包含 `name` 与 `description`，正文是给模型的完整指令。技能目录**只扫描项目内路径**（不回退到用户主目录）：

| 优先级 | 目录 | 说明 |
|---|---|---|
| 高 | `<工作区>/.nanocode/skills/` | 工作区级；同名技能覆盖项目级 |
| 低 | `<项目根>/data/skills/` | 项目级（`settings.PROJECT_SKILLS_DIR`） |

- 系统提示词只注入每个技能的 `name` + `description`（总字节上限 `settings.SKILLS_PROMPT_MAX_BYTES`=8 KiB，超出按顺序截断保留前面的技能），并附带指令：当任务与某个技能的 `description` 匹配时，必须先调用 `load_skill` 获取完整指令；没有技能时不注入该区块。
- 模型调用 `load_skill(name)` 得到三部分：`SKILL.md` 正文（上限 `settings.SKILL_BODY_MAX_BYTES`=32 KiB）、技能目录绝对路径、目录下除 `SKILL.md` 外的文件相对路径列表；需要读附带脚本/文档时直接用现有 `read` 工具。
- 容错：frontmatter 支持单/双引号；缺少 `name`/`description`、无 frontmatter、frontmatter 未闭合的 `SKILL.md` 记 warning 并跳过，不影响其他技能；`name` 与目录名不一致时以 frontmatter 的 `name` 为准并记 warning。
- 目录约定：`data/skills/.gitkeep` 让仓库保留该目录；`.gitignore` 用 `!data/skills/` 例外允许把自建技能随仓库版本化（其余 `data/` 运行数据仍忽略）。发现逻辑对不存在的目录直接返回空列表，服务启动时不会创建多余空目录；技能目录由你/Agent 创建时按需 `mkdir -p`（`write` 工具会创建父目录）。
- 单元测试：`uv run python -m unittest discover -s tests -v`（临时技能目录建在项目 `data/` 内并自动清理）。

## 前端交互增强

- **顶栏与配置浮层**:顶栏统一 28px 控件高度/8px 圆角/垂直居中,内联 SVG 图标不会被挤压裁切;「服务 / 代码面板」为带 active 状态的按钮组;上下文进度条与百分比/tokens 成组对齐;「人工审批 / 自进化 / 详细模式」统一为 switch + 明确的「开/关」文案,思考强度为统一下拉;窄屏自动隐藏品牌名/tokens 并可换行。配置面板改为固定定位的 popover(圆角/阴影/滚动/点击外部或 Esc 关闭),不撑开侧栏,包含输入补全开关、API Key 表单和只读已发现技能列表。
- **代码块与工具结果**:最终回复的 Markdown 代码块带「复制」按钮;工具结果卡片不带复制按钮,文件类工具(`read`/`write`/`edit`)的结果按参数路径的扩展名用现有 `highlight.js` 高亮。
- **精简 / 详细模式**:顶栏「详细模式」开关(局部 `useState`,不持久化)。开启 = 详细模式逐个展示工具卡片;关闭 = 精简模式把连续工具调用折叠成可展开的「工具调用 N 项」分组,不丢会话状态。
- **分段授权 / 自动续跑**:后端目前只支持逐工具人工审批中断与暂停续跑,没有分段授权/自动续跑事件协议,本项未实现,列为后续建议。
- **CodeDock(右侧代码面板)**:顶栏「代码面板」按钮打开(显示开/关状态),`React.lazy` + 动态 `import()` 按需加载(首屏不加载其 chunk),关闭即卸载;面板左缘可拖动调宽。文件树懒加载目录且**默认显示隐藏文件**(`.env`/`.gitignore`/`.env.example`/`.git` 等,`显示隐藏文件` 开关可关闭;`.git` 目录默认折叠不隐藏),大目录超过 500 项时截断并提示总数。编辑器复用现有 `highlight.js` 叠加层高亮(与 ChatArea 共享 `utils/highlight.ts`,`useDeferredValue` 避免阻塞输入,滚动同步),支持 `Ctrl+S` 保存(防重复提交,失败保留本地内容并显示错误)、未保存切换文件/关闭面板确认、>1 MiB 或二进制文件提示不加载、Python 文件根据当前内容用后端 `ast` 提取符号做轻量补全(Tab/点击接受、Esc 关闭)。
  - 后端接口(`nanocode_core/api/routes_code.py`,路径限制在工作区内):
    | 接口 | 说明 |
    |---|---|
    | `GET /api/code/tree?workspace=&path=` | 列出目录下的子目录与文件 |
    | `GET /api/code/file?workspace=&path=` | 读取文本文件(>1 MiB / 二进制返回可读错误) |
    | `POST /api/code/file` | 保存 `{workspace, path, content}` |
    | `POST /api/code/symbols` | `{content}` → `{symbols}`(标准库 `ast`,不引入新依赖) |
- **输入框 AI 补全(ghost text)**:输入停顿 ≥ 400ms 才请求,新输入/卸载用 `AbortController` 取消上一个请求,3s 超时静默失败;ghost 以覆盖层渲染在文本末尾,不改 textarea 值/高度,`Tab`/右键接受、`Esc` 或继续输入取消;接受后光标定位到文本末尾并同步滚动/聚焦;输入法组合期间(`compositionstart`→`compositionend`,`isComposing`)暂停补全请求与按键接受,组合结束恢复;请求用独立轻量提示,不进聊天历史/Agent loop。可在左侧「配置」popover 关闭「输入框 AI 补全」(关闭后不发任何请求,默认开启)。
  - 后端接口:`POST /api/completion`(`{input, context}` → `{completion}`),复用当前生效的 DeepSeek 配置,输入截断到 2 KiB、总超时 5s,任何异常/超时都返回空补全。

## 工程化能力（7 项）

1. **质量门禁（verify 工具 / 自动后置检查）**
   - 配置：工作区根目录 `verify.toml`（顶层）或 `pyproject.toml` 的 `[tool.nanocode.verify]`：
     ```toml
     enabled = true      # false 时完全关闭(自动与手动 verify 都跳过)
     auto = true         # 写入/编辑后是否自动跑门禁
     timeout = 120       # 单条命令超时(秒,1–600)
     commands = ["pytest -q", { cmd = "npm run build", cwd = "frontend" }]
     ```
   - 未配置 `commands` 时自动发现：存在 `pyproject.toml` 且当前环境已安装时运行 `pytest` / `ruff`；存在 `frontend/package.json` 时运行其 `build` / `test` 脚本；自动发现的工具不存在时按约定跳过。
   - **显式配置的必需命令不存在时门禁失败**（`status=missing` 且返回 `required command not found: ...`），不会显示 missing 却总体 PASS。
   - 配置里的 `argv` 支持 `{python}`（当前解释器）与 `{npm}`（跨平台 npm 可执行文件）占位符。本项目根目录 `verify.toml` 配置了 `{python} -m unittest discover -s tests -q`（Python 单元测试）与 `frontend` 的 `{npm} run build`；`verify --with-ui` 在质量门禁已完成前端构建时会复用构建产物跳过重复 build，避免重复/循环调用。
   - 单条命令超时(默认 120s)、输出上限 32 KiB 截断；失败生成结构化摘要（命令、退出码、关键错误行、输出片段），通过 `verify_result` 事件推给前端（消息流中的「质量门禁」可折叠卡片），并作为 SystemMessage 回传模型继续修复。
   - 普通模式：模型调用 `verify` 工具可随时运行；`verify_node` 在本批工具含 `write`/`edit` 时自动后置检查（`auto = false` 可关闭）。自进化模式：跳过自定义命令，继续由受保护的 `verify.py` 跑 compileall/evals/build，避免重复与绕过。
   - **独立验收命令（普通模式，不回滚/不提交）**：
     - CLI：`uv run python -m nanocode_core.agent.verify [--with-ui] [--web] [--cwd DIR] [--json]`；会话内 `/verify [--with-ui]`（CLI 与 Web 通用，复用现有消息流与「验收命令」卡片）。
     - 复用 `compileall`、质量门禁命令、`evals/runner.py` 与 `acceptance.py`；`--with-ui` 额外跑 Web 冒烟 + UI 冒烟。
     - 失败汇总结构化摘要（失败命令、退出码、关键错误行、截断提示，总输出 ≤ 32 KiB）回传模型，让模型在**同一轮**继续修复；全部通过直接返回摘要。全程不执行 `git commit`/`git reset`/回滚。
     - `verify.toml` 的 `enabled = false` 可关闭普通模式独立验收（返回 skipped）；自进化 `verify_node` 的 commit/回滚链保持独立，不受影响。
2. **子代理 `subagent`**
   - `subagent(task, mode="readonly"|"readwrite", max_steps=8, timeout=60)`：在隔离消息历史里运行有界循环，复用现有模型/工具，不污染主会话。
   - `readonly`（默认）只能 `read/grep/glob/load_skill`；`readwrite` 的 `write/edit` 只生成 proposed patch（diff 摘要），**不落盘**，且必须通过 `safety.check_write_path()`（受保护路径如 `nanocode_core/safety.py` 直接拒绝）；禁止递归（最大深度 1）；`max_steps`/`timeout` 生效，超时/异常/无 API Key 返回可读错误，不打断主循环；回传主 Agent 的结果硬上限 2000 字符，超出部分写入 `data/scratch/<session>/subagent_*.txt` 并附可回读路径。
   - 事件 `subagent_start` / `subagent_end`，前端在消息流中以「子代理」折叠卡片展示摘要、产物与耗时。
3. **检查点快照 / 一键回滚**
   - `graph.tool_node` 在每次 `write`/`edit` 前后把相对路径、前后内容写入现有 SQLite 的 `file_snapshots` 表（按 `session_id + 助手消息 id` 归属，不依赖 git）；`rollback_log` 记录审计。
   - 前端助手消息操作区显示「回滚此轮修改（N）」：先 `GET /api/sessions/{id}/rollback?message_id=` 预览受影响文件；后续被修改的文件标为 `conflict`，默认跳过冲突文件只回滚仍匹配的部分，二次确认后可强制覆盖或仅回滚无冲突项；取消不改任何文件；绝不执行 `git reset --hard`。
   - `POST /api/sessions/{id}/rollback`（`{message_id, force}`）执行回滚并把结果作为 SystemMessage 追加到会话 checkpoint（终态，不产生挂起任务）；快照内容保留（标记 undone）便于审计。
4. **MCP 客户端（仅 stdio）**
   - 配置固定在项目根 `<项目根>/.nanocode/mcp.json`：`{"mcpServers": {"name": {"command": "...", "args": [...], "env": {}}}}`；不读取用户主目录。
   - 标准库实现最小 JSON-RPC 2.0（initialize / tools/list / tools/call，按行 JSON），工具命名为 `mcp__<server>__<tool>`，动态注册进现有 `tools/tools_by_name`，模型绑定/分发自动生效；调用复用现有人工审批闸门（`mcp__*` 同样需要审批），自进化模式与 Review/子代理中禁用。
   - 单个 server 配置错误/启动失败/超时只记 warning 并跳过，不影响主服务启动与 Agent loop；工具参数按 `inputSchema` 生成 schema，参数上限 64 KiB、结果上限 30 KiB（超限截断/可读报错），调用超时 30s（超时返回可读错误，不挂起）；配置变化在下一次模型调用前自动重载；子进程在重载、`atexit` 与显式关闭时 `terminate → wait → kill` 清理，避免僵尸进程。
5. **代码审查 / Review 模式**
   - CLI 使用 `/review [重点]`；Web 端在输入框发送 `/review [重点]`（复用普通消息流，不需要新页面）。
   - Review 模式将工具集限制为 `read/grep/glob/git_diff/load_skill`（系统提示词明确只读要求，`llm.active_tools()` 与 `graph.tool_node` 双重拦截写/执行工具）；`git_diff` 为只读工具。
   - 无 git 或无未提交改动时 `llm_call` 直接返回清晰提示，不调用模型、不报错；有 diff 时按文件/行号输出 `blocker/warning/nit` 结构化意见（普通 Markdown 渲染）。
6. **跨会话项目级 Lessons（只读注入）**
   - 见上文自进化章节：`data/lessons.md` 自动注入 `## Project Lessons`（≤4 KiB，超限截断提示；缺失/为空不注入），与 Skills 段落独立，普通与自进化会话都生效；写入逻辑保持不变。
7. **会话 Fork / 分支**
   - `POST /api/sessions/{id}/fork`（`{message_id}`，空串 = 最新）从指定消息复制前缀消息，用 `update_state(..., as_node="llm_call")` 在新 thread 创建**单份**终态 checkpoint（不复制历史 checkpoint），原会话不受影响。
   - `sessions` 表新增 `parent_session_id` / `fork_from_message_id`，新会话标题追加「 (分支)」并继承审批/思考强度/工作区/自进化设置；新会话可独立继续对话。
   - 前端每条消息操作区有「从此处分支」按钮，创建成功后刷新会话列表并切换到新会话。

## 环境变量

| 变量 | 说明 |
|---|---|
| `DEEPSEEK_API_KEY` | DeepSeek API Key（本地保存的值优先） |
| `DEEPSEEK_API_BASE` | DeepSeek API 根地址，默认 `https://api.deepseek.com` |
| `MODEL` | 模型名，默认 `deepseek-flash` |
| `NANOCODE_DB` | SQLite 数据库路径，默认 `data/nanocode.db`（项目根目录下） |
| `NANOCODE_CONFIG` | API Key 配置文件路径，默认 `data/config.json`（项目根目录下） |
| `NANOCODE_CONTEXT_WINDOW` | 模型上下文窗口 tokens（正整数，默认 `1000000`；与真实模型窗口不一致时覆盖） |
| `NANOCODE_MAX_INPUT_TOKENS` | 单轮最大输入 Token 软/硬预算（正整数，默认窗口的 90%；超限优先微压缩旧工具结果并触发压缩，不直接报错） |
| `NANOCODE_PRICING_JSON` | 覆盖/追加模型定价的 JSON（结构见 `nanocode_core/pricing.py`；非法 JSON 只 warning 并回退内置价格表） |
| `NANOCODE_PRICING_HOLIDAYS` | 逗号分隔 `YYYY-MM-DD` 法定节假日集合，覆盖内置表（高峰/空闲判定用） |
| `NANOCODE_NO_BROWSER` | 设为 `1` 时 `nanocode.py web` 不自动打开浏览器 |

## 开发检查

```powershell
uv sync
uv run python -m compileall -q nanocode.py web_server.py nanocode_core
uv run python -m unittest discover -s tests -v   # 后端单元测试(Skills/补全/CodeDock/安全/7 项工程能力)
uv run python -m nanocode_core.agent.acceptance --with-ui --json   # 交付验收:Web 冒烟 + UI 冒烟
uv run python -m nanocode_core.agent.verify --with-ui --json       # 普通模式独立验收(不回滚/不提交)
cd frontend; npm run build    # 前端类型检查 + 构建
```

### Token 优化说明

- **外部化与可恢复性**：大工具输出落盘 `data/scratch/<session>/<tool_call_id>.txt`，历史 stub 明确包含原始行数/字符数/路径/调用 ID；模型可用 `read` 读取该路径恢复完整输出；外部化失败时降级为有限截断并附可读原因；会话删除清理 scratch，单会话受 `TOOL_OFFLOAD_MAX_FILES` / `TOOL_OFFLOAD_MAX_BYTES` 约束。
- **分层压缩**：先本地微压缩（不调用 LLM）把旧的、大型工具结果替换为一行 stub；完整摘要只在达到窗口 75% 或 `NANOCODE_MAX_INPUT_TOKENS` 预算时触发，只摘要被压缩区间，保留最近完整轮次与外部化路径引用。
- **Prompt 缓存**：稳定系统前缀 + 固定工具顺序；动态摘要移出系统前缀成为独立消息，动态 `context` 用量不进入 prompt。
- **预算监控**：每次模型调用日志记录输入/输出/缓存命中 Token；`context` 事件与现有顶栏占用条展示 `cache_read` / `cache_hit_rate` / `max_input_tokens`。

### 交付验收（web_smoke / ui_smoke）

- 手动触发：`uv run python -m nanocode_core.agent.acceptance --with-ui --json`（去掉 `--with-ui` 只跑后端 Web 冒烟）。
- `web_smoke`：用当前 Python 启动 `uvicorn web_server:app` 随机端口子进程（`NANOCODE_DB`/`NANOCODE_CONFIG` 指向项目 `data/` 内临时目录、不依赖真实 LLM），用标准库 `urllib` 检查 `GET /api/health`、`GET /api/sessions`、`GET /api/config`、`GET /api/code/tree`（断言包含 `.gitignore`/`.env.example`/`.git` 等点文件）、`POST /api/chat`（无 Key 时 `meta→error→done`）、CodeDock 保存冲突检测与原子保存；结束清理子进程与临时目录。
- `mock_model`（**模拟模型，不代表真实 DeepSeek 调用**）：启动 `tests/mock_web_server.py`（真实 app + 确定性假模型，无网络）验证成功消息流、`/api/approval-mode` 落库同步、审批拒绝/批准、停止运行中工具与 `/api/resume` 恢复。
- `ui_smoke`：执行 `npm run build`，再用已有 Node + esbuild（Vite 自带）配合 `react-dom/server` 做组件级 SSR 冒烟（HeaderBar/Composer/CodeDock/UsageStats/共享高亮工具）、模拟 `fetch` 检查前端审批同步与 CodeDock 冲突解析，并检查构建产物（CodeDock/UsageStats 懒加载 chunk 不进入首屏 HTML、chunk 内容、降采样上限 60、Markdown/highlight/react-vendor 分包后无 >500 kB 警告）；不依赖浏览器或 jsdom。
- 限制：项目未安装 Playwright/Cypress/vitest/jsdom，因此**未覆盖真实浏览器 E2E 交互**（点击、输入、截图）与真实模型联网调用；当前用 SSR/模拟 fetch/静态钩子检查 + 构建产物检查 + 后端真实服务与模拟模型冒烟作为交付门槛。
- 与 `verify.py` 集成：完整验证（`run_evals=True` 且项目根为真实仓库）提交成功后自动跑 `web_smoke`；自进化默认跳过 `ui_smoke`（耗时），可用 `run_verify(..., with_ui=True)` 或独立命令触发。验收失败只记录在 `result["acceptance"]` 并通过 notice/feedback 提示，**不触发自动回滚**。
- 普通模式独立验收：`uv run python -m nanocode_core.agent.verify --with-ui --json` 或会话内 `/verify --with-ui`，复用上述检查但**不 commit/不回滚**；失败摘要回传给模型同轮续修。

## 安全提示与权限模型

该应用允许模型执行 Shell 命令；API Key 可来自环境变量或被保存到项目根目录 `data/config.json`（目录 700、文件 600，`data/` 已在 `.gitignore` 中忽略）。请仅在本地受信任环境运行，不要将服务直接暴露到公网，也不要将真实密钥提交到仓库。

| 操作者/路径 | 权限边界 |
|---|---|
| 本机用户手动操作（浏览器 CodeDock、`/api/jobs`、审批按钮、配置） | 视为受信本机用户授权：默认只监听回环地址（`--host` 非回环会拒绝启动，非回环来源请求返回 403）；当前没有登录认证，因此不要对外监听/暴露。`/api/jobs` 以当前 OS 用户权限执行任意命令。 |
| CodeDock 保存受保护路径 | 允许用户本人手动编辑，但后端要求显式 `confirm_protected=true`，前端会弹出二次确认并显示「受保护路径」标记；Agent 的 `write/edit` 仍一律拒绝。 |
| Agent 只读工具 `read/grep/glob` | 统一经 `safety.resolve_workspace_path()` 限定在**选定工作区**内：拒绝 `..`、工作区外绝对路径及指向外部的符号链接；无需人工审批（既有只读约定）。 |
| Agent 写工具 `write/edit` | 工作区边界 + 项目 `PROTECTED_PATHS` / `EVOLVABLE_PATHS` 白名单 + 人工审批闸门（开启时）。 |
| Agent `bash` / `job_start` | 属于 `APPROVAL_TOOLS`，开启人工审批时必须先经用户授权才执行。**普通模式 Shell 的信任边界是选定的工作区 + 当前 OS 用户权限**：`check_bash_command` 只是拦截明显 `..`/`~`/环境变量/工作区外绝对路径的启发式检查，**不是可靠的 OS 沙箱**；关闭人工审批时等价于用户显式授权的完全信任模式，仅应在受信工作区使用。普通模式 Shell 可通过重定向修改工作区内任意文件（包括项目受保护路径），无法用正则可靠阻止；需要强隔离时请使用操作系统容器/沙箱或保持审批开启。 |
| 自进化模式 | 保持严格限制：`bash` 只允许只读/验证白名单，按参数列表直接执行（不经过 shell），拒绝重定向/操作符/内联执行；`write/edit` 仍受受保护路径与可进化白名单约束。 |
| 外部监听 | 当前不支持：`nanocode web --host 0.0.0.0` 会拒绝启动，非回环客户端请求 403；需先设计身份认证、CSRF/来源防护与危险操作授权后再开放。 |
