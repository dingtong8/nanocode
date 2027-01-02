/** UI 组件冒烟入口(由 tests/ui_smoke.mjs 用 esbuild 打包后以 react-dom/server 渲染)。 */

import { renderToStaticMarkup } from "react-dom/server";
import { HeaderBar } from "../frontend/src/components/HeaderBar";
import CodeDock from "../frontend/src/components/CodeDock";
import { Composer } from "../frontend/src/components/Composer";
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

export function runSmoke(): Check[] {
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
        auto_compact_percent: 40,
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
    />,
  );
  checks.push(
    checkHtml("HeaderBar renders key controls", headerHtml, [
      "服务",
      "代码面板",
      "人工审批：关",
      "自进化：关",
      "详细模式：开",
      "思考",
      "3.3%",
      "压缩上下文",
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

  return checks;
}
