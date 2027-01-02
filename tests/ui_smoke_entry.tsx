/** UI 组件冒烟入口(由 tests/ui_smoke.mjs 用 esbuild 打包后以 react-dom/server 渲染)。 */

import { renderToStaticMarkup } from "react-dom/server";
import { HeaderBar } from "../frontend/src/components/HeaderBar";
import CodeDock from "../frontend/src/components/CodeDock";
import UsageStats, {
  MAX_CHART_POINTS,
  downsampleBuckets,
} from "../frontend/src/components/UsageStats";
import { Composer } from "../frontend/src/components/Composer";
import { CodeApiError, saveCodeFile, setApprovalMode } from "../frontend/src/api";
import { highlightText, languageForPath } from "../frontend/src/utils/highlight";

type Check = { name: string; ok: boolean; detail: string };

function checkHtml(name: string, html: string, needles: string[]): Check {
  const missing = needles.filter((needle) => !html.includes(needle));
  return {
    name,
    ok: missing.length === 0,
    detail: missing.length ? `missing: ${missing.join(", ")}` : `html ${html.length} chars`,
  };
}

export async function runSmoke(): Promise<Check[]> {
  const checks: Check[] = [];

  const headerHtml = renderToStaticMarkup(
    <HeaderBar
      config={null}
      onOpenConfig={() => {}}
      jobCounts={{ total: 1, running: 0 }}
      jobsOpen={false}
      onToggleJobs={() => {}}
      sessionId="smoke-session"
      context={{
        tokens: 33300,
        window: 1_000_000,
        percent: 3.3,
        auto_compact_percent: 75,
        messages: 2,
        has_summary: false,
        exact: true,
        input_tokens: 1,
        output_tokens: 2,
        cache_read: 0,
      }}
      compacting={false}
      compaction={null}
      summary=""
      showSummary={false}
      onToggleSummary={() => {}}
      onCompact={() => {}}
      compactDisabled={false}
      approvalRequired={false}
      onToggleApproval={() => {}}
      approvalPending={false}
      evolution={false}
      onToggleEvolution={() => {}}
      reasoningEffort="high"
      onChangeReasoning={() => {}}
      remoteRunning={false}
      compactMode={false}
      onToggleCompact={() => {}}
      codeOpen={false}
      onToggleCode={() => {}}
      statsOpen={false}
      onToggleStats={() => {}}
    />,
  );
  checks.push(
    checkHtml("HeaderBar renders key controls", headerHtml, [
      "服务",
      "代码面板",
      "统计",
      "人工审批：关",
      "自进化：关",
      "详细模式：开",
      "思考",
      "3.3%",
      "压缩上下文",
      "缓存命中",
    ]),
  );

  const composerHtml = renderToStaticMarkup(
    <Composer
      input="hello"
      setInput={() => {}}
      images={[]}
      streaming={false}
      stopping={false}
      remoteRunning={false}
      fileInputRef={{ current: null }}
      onPaste={() => {}}
      onDrop={() => {}}
      onPickFiles={() => {}}
      onRemoveImage={() => {}}
      onSend={() => {}}
      onStop={() => {}}
      evolution={false}
      completionEnabled={true}
      completionContext=""
    />,
  );
  checks.push(
    checkHtml("Composer renders textarea and send button", composerHtml, [
      "<textarea",
      "输入消息，Enter 发送，Shift+Enter 换行；可粘贴或拖拽图片",
      "发送",
    ]),
  );

  const dockHtml = renderToStaticMarkup(
    <CodeDock workspace="." onClose={() => {}} onDirtyChange={() => {}} />,
  );
  checks.push(
    checkHtml("CodeDock renders panel shell and hidden toggle", dockHtml, [
      "代码面板",
      "显示隐藏文件",
      "刷新",
      "未选择文件",
    ]),
  );

  const statsHtml = renderToStaticMarkup(<UsageStats onClose={() => {}} />);
  checks.push(
    checkHtml("UsageStats renders overview, granularity control, empty state and table headers", statsHtml, [
      "Token 与费用统计",
      "日",
      "周",
      "月",
      "年",
      "总 Token",
      "总费用",
      "缓存命中率",
      "调用次数",
      "主对话",
      "辅助调用",
      "费用为按公开价目表估算，仅供参考，最终以 DeepSeek 控制台实际账单为准。",
      "统计区间：最近 30 天（按日）",
      "会话范围：全部会话",
      "当前会话",
      "全部会话",
      "暂无用量记录",
      "发起对话或使用输入补全后，这里会自动记录 Token 消耗。",
      "时间",
      "会话",
      "调用类型",
      "模型",
      "输入",
      "输出",
      "缓存命中",
      "费用",
    ]),
  );

  const syntheticBuckets = Array.from({ length: 180 }, (_, i) => ({
    bucket: `2026-01-${String((i % 28) + 1).padStart(2, "0")}`,
    prompt_tokens: 100 + i,
    completion_tokens: 20 + i,
    cache_hit_tokens: 30 + i,
    cache_miss_tokens: 70,
    reasoning_tokens: 10,
    total_tokens: 120 + 2 * i,
    cost: 0.01 * (i + 1),
    call_count: 1,
  }));
  const sampled = downsampleBuckets(syntheticBuckets);
  const totalTokens = syntheticBuckets.reduce((sum, item) => sum + item.total_tokens, 0);
  const sampledTokens = sampled.reduce((sum, item) => sum + item.total_tokens, 0);
  checks.push({
    name: "UsageStats downsamples chart buckets to max 60 points without losing totals",
    ok:
      sampled.length <= MAX_CHART_POINTS &&
      sampled.length > 0 &&
      sampledTokens === totalTokens &&
      downsampleBuckets(syntheticBuckets.slice(0, 10)).length === 10,
    detail: `points=${sampled.length}, tokens=${sampledTokens}/${totalTokens}`,
  });

  const pyHtml = highlightText("def greet(name):\n    return name\n", languageForPath("demo.py"));
  checks.push({
    name: "shared highlight utility highlights Python",
    ok: pyHtml.includes("hljs-keyword") && pyHtml.includes("hljs-title"),
    detail: pyHtml.slice(0, 160),
  });
  const escaped = highlightText("<script>alert(1)</script>", null);
  checks.push({
    name: "shared highlight utility escapes plain text",
    ok: escaped.includes("&lt;script&gt;") && !escaped.includes("<script>"),
    detail: escaped,
  });

  // 前端 API 交互冒烟(模拟 fetch,无真实浏览器/服务):审批开关同步与 CodeDock 冲突解析
  const calls: { url: string; body: Record<string, unknown> }[] = [];
  let payload: Record<string, unknown> = {};
  const originalFetch = globalThis.fetch;
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
    calls.push({ url: String(input), body });
    return {
      ok: true,
      status: 200,
      json: async () => payload,
    } as Response;
  }) as typeof fetch;
  try {
    payload = { ok: true, approval_required: true };
    const approval = await setApprovalMode("sid-1", true);
    const approveCall = calls[calls.length - 1];
    checks.push({
      name: "frontend approval sync posts enabled and uses confirmed value",
      ok:
        approval.approval_required === true &&
        approveCall.url === "/api/approval-mode" &&
        approveCall.body.session_id === "sid-1" &&
        approveCall.body.enabled === true,
      detail: JSON.stringify(approveCall),
    });

    payload = { ok: false, error: "有工具调用等待人工审批，请先批准或拒绝" };
    let approveError = "";
    try {
      await setApprovalMode("sid-1", false);
    } catch (err) {
      approveError = (err as Error).message;
    }
    checks.push({
      name: "frontend approval sync surfaces backend failure as readable error",
      ok: approveError.includes("等待人工审批"),
      detail: approveError || "no error",
    });

    payload = { ok: true, path: "a.txt", size: 6, hash: "h2" };
    const saved = await saveCodeFile("ws", "a.txt", "local\n", "h1", true);
    const saveCall = calls[calls.length - 1];
    checks.push({
      name: "CodeDock save sends base_hash and protected confirmation",
      ok:
        saved.hash === "h2" &&
        saveCall.url === "/api/code/file" &&
        saveCall.body.base_hash === "h1" &&
        saveCall.body.confirm_protected === true &&
        saveCall.body.content === "local\n",
      detail: JSON.stringify(saveCall.body),
    });

    payload = {
      ok: false,
      code: "conflict",
      error: "文件版本冲突",
      current_hash: "h-new",
      current_content: "remote\n",
    };
    let conflict: CodeApiError | null = null;
    try {
      await saveCodeFile("ws", "a.txt", "local\n", "h-old");
    } catch (err) {
      if (err instanceof CodeApiError) conflict = err;
    }
    checks.push({
      name: "CodeDock conflict response keeps remote hash/content for reload or compare",
      ok:
        Boolean(conflict) &&
        conflict?.code === "conflict" &&
        conflict?.data?.current_hash === "h-new" &&
        conflict?.data?.current_content === "remote\n",
      detail: conflict ? String(conflict.message) : "no conflict error",
    });
  } finally {
    globalThis.fetch = originalFetch;
  }

  return checks;
}
