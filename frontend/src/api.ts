import type {
  ConfigView,
  ContextUsage,
  Health,
  JobInfo,
  ReasoningEffort,
  SessionDetail,
  SessionMeta,
} from "./types";

/** 后端流式事件(NDJSON,每行一个);与 nanocode_core/api/__init__.py 的协议对应 */
export type AgentEvent =
  | { type: "meta"; session_id: string; model: string; cwd: string }
  | { type: "token"; content: string }
  /** 思考模式下模型输出的思维链增量 */
  | { type: "reasoning"; content: string }
  | { type: "tool_start"; id: string; name: string; args: Record<string, unknown> }
  | { type: "tool_end"; id: string; result: string; cancelled?: boolean }
  | { type: "context"; context: Partial<ContextUsage> }
  | { type: "compacting"; manual: boolean; focus: string }
  | {
      type: "compaction";
      manual: boolean;
      skipped: boolean;
      summarized: number;
      kept: number;
      tokens_before: number;
      tokens_after: number;
      focus: string;
    }
  | { type: "approval_request"; id: string; name: string; args: Record<string, unknown> }
  /** 自进化验证结果:committed=已验证并提交,rolled_back=验证失败已回滚 */
  | { type: "notice"; status?: string; level?: string; content: string }
  /** 质量门禁结果(verify 工具或写入后自动检查) */
  | {
      type: "verify_result";
      source?: string;
      ok: boolean;
      skipped?: boolean;
      summary: string;
      commands?: {
        command?: string;
        ok?: boolean;
        status?: string;
        exit_code?: number | null;
        key_lines?: string[];
      }[];
    }
  | { type: "subagent_start"; id: string; task: string; mode: string }
  | {
      type: "subagent_end";
      id: string;
      ok: boolean;
      mode?: string;
      summary?: string;
      elapsed?: number;
      artifacts?: string[];
      error?: string;
    }
  | { type: "stopped"; resumable?: boolean }
  | { type: "error"; content: string }
  | { type: "done" };

// ------------------------------------------------------------------ 通用请求

/** 从非 2xx 响应里取可读的错误信息(后端可能返回 {error} 或 {detail}) */
async function errorMessage(res: Response): Promise<string> {
  let message = `HTTP ${res.status}`;
  try {
    const data = (await res.json()) as { error?: string; detail?: string };
    message = data.error || data.detail || message;
  } catch {
    // 忽略非 JSON 错误体
  }
  return message;
}

/** 流式 POST,逐行解析 NDJSON 事件 */
async function streamNdjson(
  url: string,
  body: unknown,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!res.ok || !res.body) throw new Error(await errorMessage(res));

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let newline: number;
    while ((newline = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, newline).trim();
      buffer = buffer.slice(newline + 1);
      if (line) onEvent(JSON.parse(line) as AgentEvent);
    }
  }
}

/** 普通 JSON POST;后端返回 {ok:false,error} 时抛出该错误 */
async function postJson<T>(url: string, body: unknown): Promise<T> {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = (await res.json()) as T & { error?: string; ok?: boolean };
  if (data.error || data.ok === false) throw new Error(data.error || "请求失败");
  return data;
}

/** 普通 JSON GET(非 2xx 抛错) */
async function getJson<T>(url: string): Promise<T> {
  const res = await fetch(url);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()) as T;
}

// ------------------------------------------------------------------ 运行一轮对话

/** 发送一条用户消息（可带图片） */
export type ChatPayload = {
  message: string;
  sessionId: string;
  /** 随消息一起发的图片（data URL 列表） */
  images: string[];
  approvalRequired: boolean;
  /** 自进化模式:消息作为进化目标,单次闭环 */
  evolution: boolean;
  reasoningEffort: ReasoningEffort;
  /** 工作区目录(绝对路径;空串 = 默认工作区) */
  workspace: string;
};

/** 发起一轮对话(后端流式返回事件) */
export async function chatStream(
  payload: ChatPayload,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamNdjson(
    "/api/chat",
    {
      message: payload.message,
      session_id: payload.sessionId,
      images: payload.images,
      approval_required: payload.approvalRequired,
      evolution: payload.evolution,
      reasoning_effort: payload.reasoningEffort,
      workspace: payload.workspace,
    },
    onEvent,
    signal,
  );
}

/** 从 checkpoint 恢复被停止的运行 */
export async function resumeStream(
  sessionId: string,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamNdjson("/api/resume", { session_id: sessionId }, onEvent, signal);
}

/** 人工审批:批准或拒绝一个 bash/write/edit 工具调用,批准后后端继续执行 */
export async function approveStream(
  sessionId: string,
  decision: "approve" | "reject",
  toolCallId: string,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamNdjson(
    "/api/approve",
    { session_id: sessionId, decision, tool_call_id: toolCallId },
    onEvent,
    signal,
  );
}

/** 主动压缩上下文(旧消息换成摘要),focus 为可选的压缩重点 */
export async function compactStream(
  sessionId: string,
  focus: string,
  onEvent: (event: AgentEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  return streamNdjson("/api/compact", { session_id: sessionId, focus }, onEvent, signal);
}

/** 请求后端停止当前运行 */
export async function stopRun(sessionId: string): Promise<void> {
  await fetch("/api/stop", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId }),
  });
}

// ------------------------------------------------------------------ 会话

/** 目录列表的某一项 */
export type DirEntry = { name: string; path: string };

export async function fetchSessions(): Promise<SessionMeta[]> {
  const data = await getJson<{ sessions?: SessionMeta[] }>("/api/sessions");
  return data.sessions ?? [];
}

/** 读取会话元数据 + 由 checkpoint 还原的历史消息 */
export async function fetchSession(sessionId: string): Promise<SessionDetail> {
  const data = await getJson<SessionDetail & { error?: string }>(
    `/api/sessions/${encodeURIComponent(sessionId)}`,
  );
  if (data.error) throw new Error(data.error);
  return data;
}

export async function deleteSession(sessionId: string): Promise<void> {
  await fetch(`/api/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
}

/** 切换会话的工作区(下一轮生效) */
export async function saveWorkspace(
  sessionId: string,
  workspace: string,
): Promise<{ workspace: string; is_default: boolean }> {
  const data = await postJson<{ workspace?: string; is_default?: boolean }>("/api/workspace", {
    session_id: sessionId,
    workspace,
  });
  return { workspace: data.workspace ?? "", is_default: Boolean(data.is_default) };
}

/** 列出某个目录下的子目录(给工作区选择器用) */
export async function listDirs(
  path: string,
): Promise<{ path: string; parent: string; dirs: DirEntry[] }> {
  const query = path ? `?path=${encodeURIComponent(path)}` : "";
  const data = await getJson<{ path?: string; parent?: string; dirs?: DirEntry[] }>(
    `/api/fs/dirs${query}`,
  );
  return { path: data.path ?? path, parent: data.parent ?? "", dirs: data.dirs ?? [] };
}

/** 切换会话的人工审批开关(立即生效,本轮也生效;返回后端确认的权威值) */
export async function setApprovalMode(
  sessionId: string,
  enabled: boolean,
): Promise<{ ok: boolean; approval_required: boolean }> {
  return postJson<{ ok: boolean; approval_required: boolean }>("/api/approval-mode", {
    session_id: sessionId,
    enabled,
  });
}

/** 切换会话的自进化模式(与人工审批开关独立,持久化) */
export async function setEvolutionMode(sessionId: string, evolution: boolean): Promise<void> {
  await postJson("/api/evolution", { session_id: sessionId, evolution });
}

/** 切换会话的思考强度(none/low/high/max,下一轮生效) */
export async function setReasoningEffort(
  sessionId: string,
  effort: ReasoningEffort,
): Promise<void> {
  await postJson("/api/reasoning-effort", { session_id: sessionId, effort });
}

// ------------------------------------------------------------------ 配置(API Key)

export async function fetchHealth(): Promise<Health> {
  return getJson<Health>("/api/health");
}

/** 读取配置概览(API Key 是否就绪、来源、脱敏提示) */
export async function fetchConfig(): Promise<ConfigView> {
  return getJson<ConfigView>("/api/config");
}

/** 保存用户输入的 API Key(后端会先校验,无效则返回 error) */
export async function saveApiKey(
  apiKey: string,
): Promise<{ ok: boolean; config?: ConfigView; error?: string; warning?: string }> {
  const res = await fetch("/api/config/api-key", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ api_key: apiKey }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

/** 清除网页端保存的 API Key(环境变量里的仍然生效) */
export async function clearApiKey(): Promise<{ ok: boolean; config?: ConfigView }> {
  const res = await fetch("/api/config/api-key", { method: "DELETE" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

/** 只读技能列表项(name + description) */
export type SkillInfo = { name: string; description: string };

/** 读取已发现技能(项目级 data/skills + 工作区级 .nanocode/skills) */
export async function fetchSkills(workspace: string): Promise<SkillInfo[]> {
  const query = workspace ? `?workspace=${encodeURIComponent(workspace)}` : "";
  try {
    const res = await fetch(`/api/skills${query}`);
    if (!res.ok) return [];
    const data = (await res.json()) as { ok?: boolean; skills?: SkillInfo[] };
    return data.ok === false ? [] : (data.skills ?? []);
  } catch {
    return [];
  }
}

/** 检测环境变量 DEEPSEEK_API_KEY 是否可用 */
export async function detectEnvKey(): Promise<{
  ok: boolean;
  detected: boolean;
  hint: string;
  env_key_name: string;
  config?: ConfigView;
}> {
  const res = await fetch("/api/config/detect", { method: "POST" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

// ------------------------------------------------------------------ Token 用量统计

export type UsageGranularity = "day" | "week" | "month" | "year";

export type UsageCallType =
  | "chat"
  | "title"
  | "input_completion"
  | "compact"
  | "subagent"
  | "review"
  | "verify"
  | "other";

export type UsageBucket = {
  bucket: string;
  prompt_tokens: number;
  completion_tokens: number;
  cache_hit_tokens: number;
  cache_miss_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  cost: number;
  call_count: number;
};

export type UsagePricing = {
  model: string;
  requested_model?: string;
  fallback?: boolean;
  currency: string;
  unit: string;
  period: "peak" | "off_peak";
  rates: {
    peak: { cache_hit: number; cache_miss: number; output: number };
    off_peak: { cache_hit: number; cache_miss: number; output: number };
  };
};

export type UsageSummary = {
  total_tokens: number;
  prompt_tokens: number;
  completion_tokens: number;
  cache_hit_tokens: number;
  cache_miss_tokens: number;
  reasoning_tokens: number;
  cache_hit_rate: number;
  call_count: number;
  main_calls: number;
  aux_calls: number;
  call_type_counts: Record<string, number>;
  incomplete_calls?: number;
  unknown_calls?: number;
  total_cost: number;
  cost: number;
  session_id?: string;
  model: string;
  pricing: UsagePricing;
};

export type UsageRecentItem = {
  id: number;
  session_id: string;
  created_at: string;
  model: string;
  prompt_tokens: number;
  completion_tokens: number;
  cache_hit_tokens: number;
  cache_miss_tokens: number;
  total_tokens: number;
  cost: number;
  reasoning_tokens?: number;
  call_type?: UsageCallType;
  status?: "complete" | "incomplete" | "unknown";
};

export async function fetchUsageStats(
  granularity: UsageGranularity,
  from = "",
  to = "",
  sessionId = "",
): Promise<{ granularity: UsageGranularity; from: string; to: string; buckets: UsageBucket[] }> {
  const query = new URLSearchParams({ granularity });
  if (from) query.set("from", from);
  if (to) query.set("to", to);
  if (sessionId) query.set("session_id", sessionId);
  const data = await getJson<
    { ok?: boolean; error?: string; granularity?: UsageGranularity; from?: string; to?: string; buckets?: UsageBucket[] }
  >(`/api/usage/stats?${query.toString()}`);
  if (data.ok === false) throw new Error(data.error || "加载用量趋势失败");
  return {
    granularity: data.granularity ?? granularity,
    from: data.from ?? from,
    to: data.to ?? to,
    buckets: data.buckets ?? [],
  };
}

export async function fetchUsageSummary(sessionId = ""): Promise<UsageSummary> {
  const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : "";
  const data = await getJson<UsageSummary & { ok?: boolean; error?: string }>(
    `/api/usage/summary${query}`,
  );
  if (data.ok === false) throw new Error(data.error || "加载用量概览失败");
  return data;
}

export async function fetchUsageRecent(limit = 50, sessionId = ""): Promise<UsageRecentItem[]> {
  const query = new URLSearchParams({ limit: String(limit) });
  if (sessionId) query.set("session_id", sessionId);
  const data = await getJson<{ ok?: boolean; error?: string; items?: UsageRecentItem[] }>(
    `/api/usage/recent?${query.toString()}`,
  );
  if (data.ok === false) throw new Error(data.error || "加载最近调用失败");
  return data.items ?? [];
}

// ------------------------------------------------------------------ 后台任务(服务)

/** 后台任务(服务)列表:sessionId 为空 = 列全部 */
export async function fetchJobs(sessionId: string): Promise<JobInfo[]> {
  const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : "";
  const data = await getJson<{ jobs?: JobInfo[] }>(`/api/jobs${query}`);
  return data.jobs ?? [];
}

/** 启动一个后台任务(命令在会话工作区里跑) */
export async function startJob(
  sessionId: string,
  cmd: string,
  name = "",
): Promise<{ ok: boolean; job?: JobInfo; error?: string }> {
  const res = await fetch("/api/jobs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, cmd, name }),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function stopJob(jobId: string): Promise<{ ok: boolean; error?: string }> {
  const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/stop`, { method: "POST" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function restartJob(
  jobId: string,
): Promise<{ ok: boolean; job?: JobInfo; error?: string }> {
  const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/restart`, { method: "POST" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function removeJob(jobId: string): Promise<void> {
  await fetch(`/api/jobs/${encodeURIComponent(jobId)}`, { method: "DELETE" });
}

// ------------------------------------------------------------------ 回滚 / Fork

export type RollbackFilePreview = {
  path: string;
  status: "clean" | "conflict" | "skipped" | "already_restored" | "error";
  reason: string;
};

export type RollbackPreview = {
  ok: boolean;
  error?: string;
  message_id?: string;
  files?: RollbackFilePreview[];
  conflicts?: string[];
  has_conflicts?: boolean;
  restorable?: string[];
};

export type RollbackResult = {
  ok: boolean;
  error?: string;
  message?: string;
  restored?: string[];
  skipped?: { path: string; reason: string }[];
  failed?: { path: string; reason: string }[];
  conflicts?: string[];
  notified_model?: boolean;
};

/** 预览某条助手消息修改过的文件与冲突状态(不修改文件) */
export async function previewRollback(
  sessionId: string,
  messageId: string,
): Promise<RollbackPreview> {
  const query = `?message_id=${encodeURIComponent(messageId)}`;
  return getJson<RollbackPreview>(
    `/api/sessions/${encodeURIComponent(sessionId)}/rollback${query}`,
  );
}

/** 回滚某条助手消息修改过的文件;force=true 才覆盖后续被修改的冲突文件 */
export async function rollbackSession(
  sessionId: string,
  messageId: string,
  force: boolean,
): Promise<RollbackResult> {
  return postJson<RollbackResult>(
    `/api/sessions/${encodeURIComponent(sessionId)}/rollback`,
    { message_id: messageId, force },
  );
}

/** 从某条消息 fork 新会话 */
export async function forkSession(
  sessionId: string,
  messageId: string,
): Promise<{
  ok: boolean;
  session_id?: string;
  title?: string;
  error?: string;
}> {
  return postJson(`/api/sessions/${encodeURIComponent(sessionId)}/fork`, {
    message_id: messageId,
  });
}

/** 读取 job 最近的输出(抽屉里展开日志时轮询) */
export async function fetchJobLogs(
  jobId: string,
  lines = 200,
): Promise<{ logs: string; job?: JobInfo }> {
  const data = await getJson<{ logs?: string; job?: JobInfo }>(
    `/api/jobs/${encodeURIComponent(jobId)}/logs?lines=${lines}`,
  );
  return { logs: data.logs ?? "", job: data.job };
}

// ------------------------------------------------------------------ CodeDock(工作区文件)

/** 文件树一项:目录或文件(路径相对工作区) */
export type CodeTreeEntry = {
  name: string;
  path: string;
  type: "dir" | "file";
  size?: number;
};

/** CodeDock 接口错误:保留后端结构化字段(如 version conflict 的 code/current_*) */
export class CodeApiError extends Error {
  code?: string;
  data?: Record<string, unknown>;

  constructor(message: string, code?: string, data?: Record<string, unknown>) {
    super(message);
    this.name = "CodeApiError";
    this.code = code;
    this.data = data;
  }
}

/** 解析 CodeDock 接口响应:{ok:false,error} 转成可读错误 */
async function codeJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  let data: (T & { ok?: boolean; error?: string; code?: string }) | null = null;
  try {
    data = (await res.json()) as T & { ok?: boolean; error?: string; code?: string };
  } catch {
    // 非 JSON 响应按 HTTP 状态报错
  }
  if (!res.ok || !data || data.ok === false) {
    throw new CodeApiError(
      data?.error || `HTTP ${res.status}`,
      data?.code,
      data as Record<string, unknown> | undefined,
    );
  }
  return data;
}

/** 列出工作区内某目录的子目录与文件(文件树;含点文件,过多时 truncated=true) */
export async function fetchCodeTree(
  workspace: string,
  path = "",
): Promise<{ path: string; entries: CodeTreeEntry[]; truncated: boolean; total: number }> {
  const query = `workspace=${encodeURIComponent(workspace)}&path=${encodeURIComponent(path)}`;
  const data = await codeJson<{
    path?: string;
    entries?: CodeTreeEntry[];
    truncated?: boolean;
    total?: number;
  }>(`/api/code/tree?${query}`);
  const entries = data.entries ?? [];
  return {
    path: data.path ?? path,
    entries,
    truncated: Boolean(data.truncated),
    total: data.total ?? entries.length,
  };
}

/** 读取工作区内的文本文件(过大/二进制会返回可读错误) */
export async function readCodeFile(
  workspace: string,
  path: string,
): Promise<{
  path: string;
  content: string;
  size: number;
  hash: string;
  protected: boolean;
  protectedPath: string;
}> {
  const query = `workspace=${encodeURIComponent(workspace)}&path=${encodeURIComponent(path)}`;
  const data = await codeJson<{
    path?: string;
    content?: string;
    size?: number;
    hash?: string;
    protected?: boolean;
    protected_path?: string;
  }>(`/api/code/file?${query}`);
  return {
    path: data.path ?? path,
    content: data.content ?? "",
    size: data.size ?? 0,
    hash: data.hash ?? "",
    protected: Boolean(data.protected),
    protectedPath: data.protected_path ?? "",
  };
}

/** 保存编辑后的文件内容;baseHash 用于冲突检测,受保护路径需显式 confirmProtected */
export async function saveCodeFile(
  workspace: string,
  path: string,
  content: string,
  baseHash: string,
  confirmProtected = false,
): Promise<{ path: string; size: number; hash: string }> {
  const data = await codeJson<{ path?: string; size?: number; hash?: string }>("/api/code/file", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      workspace,
      path,
      content,
      base_hash: baseHash,
      confirm_protected: confirmProtected,
    }),
  });
  return { path: data.path ?? path, size: data.size ?? 0, hash: data.hash ?? baseHash };
}

/** 用后端 ast 提取当前 Python 文件符号(失败返回空列表,不打扰编辑) */
export async function fetchPythonSymbols(
  content: string,
  signal?: AbortSignal,
): Promise<string[]> {
  try {
    const res = await fetch("/api/code/symbols", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content }),
      signal,
    });
    if (!res.ok) return [];
    const data = (await res.json()) as { symbols?: string[] };
    return data.symbols ?? [];
  } catch {
    return [];
  }
}

// ------------------------------------------------------------------ 输入框 AI 补全

/** 请求输入框 ghost text 补全;失败/超时/非 2xx 一律返回空串(静默失败) */
export async function fetchInputCompletion(
  input: string,
  context: string,
  signal?: AbortSignal,
  sessionId = "",
): Promise<string> {
  try {
    const res = await fetch("/api/completion", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ input, context, session_id: sessionId }),
      signal,
    });
    if (!res.ok) return "";
    const data = (await res.json()) as { completion?: string };
    return typeof data.completion === "string" ? data.completion : "";
  } catch {
    return "";
  }
}
