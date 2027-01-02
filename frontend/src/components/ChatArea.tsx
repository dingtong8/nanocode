/** 消息区:用户气泡 / 助手回合(思维链 + Markdown + 工具卡片)+ 恢复提示 + 错误横幅。 */

import { memo, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import rehypeHighlight from "rehype-highlight";
import remarkGfm from "remark-gfm";
import ReactMarkdown from "react-markdown";
import "highlight.js/styles/github.css";
import type { SubagentPart, ToolPart, Turn, VerifyPart } from "../types";
import { highlightForPath } from "../utils/highlight";

type Props = {
  turns: Turn[];
  streaming: boolean;
  canResume: boolean;
  remoteRunning: boolean;
  approvalPending: boolean;
  banner: string | null;
  chatRef: { current: HTMLElement | null };
  onScroll: () => void;
  onResume: () => void;
  /** 精简模式:把工具调用折叠成一组(详细模式逐个展示) */
  compactMode: boolean;
  /** 从某条消息 fork / 回滚该轮文件修改 */
  onFork: (messageId: string) => void;
  onRollback: (messageId: string) => void;
  actionsDisabled: boolean;
};

export function ChatArea(props: Props) {
  const { turns, streaming, compactMode } = props;
  return (
    <main className="chat" ref={props.chatRef} onScroll={props.onScroll}>
      {turns.length === 0 && (
        <div className="empty">
          向 Agent 提问,它可以读写文件、执行命令来帮你完成编码任务。
        </div>
      )}
      {turns.map((turn, i) => (
        <div key={i} className={`turn ${turn.role}`}>
          {turn.role === "user" ? (
            <UserTurn turn={turn} />
          ) : (
            <AssistantTurn
              turn={turn}
              liveTurn={streaming && i === turns.length - 1}
              compactMode={compactMode}
            />
          )}
          {turn.id && (
            <TurnActions
              turn={turn}
              disabled={props.actionsDisabled}
              onFork={props.onFork}
              onRollback={props.onRollback}
            />
          )}
        </div>
      ))}
      {props.canResume && !streaming && !props.remoteRunning && !props.approvalPending && (
        <div className="resume-hint">
          检测到上次运行有未完成的步骤,可从检查点继续。
          <button className="resume-btn" onClick={props.onResume}>
            ▶ 继续运行
          </button>
        </div>
      )}
      {props.banner && <div className="banner">{props.banner}</div>}
    </main>
  );
}

/** 用户回合:文本 + 附图缩略图 */
function UserTurn({ turn }: { turn: Turn }) {
  return (
    <div className="user-bubble">
      {turn.parts.map((part, j) =>
        part.kind === "image" ? (
          <img key={j} className="user-image" src={part.url} alt="附图" />
        ) : part.kind === "text" && part.text ? (
          <div key={j} className="user-text">
            {part.text}
          </div>
        ) : null,
      )}
    </div>
  );
}

/** 助手回合:思维链折叠块 + Markdown 正文 + 工具卡片(精简模式折叠成组) */
function AssistantTurn(props: { turn: Turn; liveTurn: boolean; compactMode: boolean }) {
  const { turn, liveTurn, compactMode } = props;
  const items: ReactNode[] = [];
  let group: ToolPart[] = [];
  let groupStart = 0;

  const flushGroup = () => {
    if (group.length === 0) return;
    items.push(<ToolGroup key={`group-${groupStart}`} parts={group} />);
    group = [];
  };

  turn.parts.forEach((part, j) => {
    const isLast = j === turn.parts.length - 1;
    const live = liveTurn && isLast;
    if (part.kind === "tool") {
      if (compactMode) {
        if (group.length === 0) groupStart = j;
        group.push(part);
      } else {
        items.push(<ToolCard key={part.id || j} part={part} />);
      }
      return;
    }
    flushGroup();
    if (part.kind === "reasoning") {
      items.push(<ReasoningBlock key={j} text={part.text} live={live} />);
    } else if (part.kind === "text") {
      if (part.text) {
        items.push(
          <div key={j} className={`assistant-text ${live ? "streaming" : ""}`}>
            <Markdown text={part.text} />
          </div>,
        );
      }
    } else if (part.kind === "verify") {
      items.push(<VerifyCard key={`verify-${j}`} part={part} />);
    } else if (part.kind === "subagent") {
      items.push(<SubagentCard key={`subagent-${part.id || j}`} part={part} />);
    }
    // 图片只出现在用户回合里
  });
  flushGroup();

  return <div className="assistant-parts">{items}</div>;
}

// 插件数组提到模块级:每次 render 新建数组会让 ReactMarkdown 认为配置变了,
// 等价于每次都为整段文本重新构造解析器
const REMARK_PLUGINS = [remarkGfm];
const REHYPE_PLUGINS = [rehypeHighlight];

/** 最终回复里的代码块:在 rehype-highlight 高亮结果上方加复制按钮 */
function MarkdownPre({ children }: { children?: ReactNode }) {
  const preRef = useRef<HTMLPreElement>(null);
  const [copied, setCopied] = useState(false);

  const copy = async () => {
    const text = preRef.current?.textContent ?? "";
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1200);
    } catch {
      // 剪贴板不可用时静默忽略
    }
  };

  return (
    <div className="code-block">
      <button className="code-copy" onClick={() => void copy()} title="复制代码">
        {copied ? "已复制" : "复制"}
      </button>
      <pre ref={preRef}>{children}</pre>
    </div>
  );
}

const MARKDOWN_COMPONENTS = { pre: MarkdownPre };

/** 助手回复的 Markdown 渲染(GFM + 代码高亮,github.css 主题) */
const Markdown = memo(function Markdown({ text }: { text: string }) {
  return (
    <div className="markdown">
      <ReactMarkdown
        remarkPlugins={REMARK_PLUGINS}
        rehypePlugins={REHYPE_PLUGINS}
        components={MARKDOWN_COMPONENTS}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
});

/** 思考过程(思考模式下模型输出的思维链),可折叠,默认折叠 */
function ReasoningBlock({ text, live }: { text: string; live: boolean }) {
  // 默认折叠:不打扰正文阅读,想看再点开;点开/收起后以用户的选择为准
  const [open, setOpen] = useState(false);

  return (
    <details className="reasoning" open={open} onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>
        思考过程
        {live ? (
          <span className="reasoning-live">思考中…</span>
        ) : (
          <span className="reasoning-size">{text.length} 字</span>
        )}
      </summary>
      <pre className="reasoning-body">{text}</pre>
    </details>
  );
}

const TOOL_ICONS: Record<string, string> = {
  bash: "$",
  read: "📄",
  write: "✏️",
  edit: "✂️",
  grep: "🔍",
  glob: "🗂",
  git_diff: "🧾",
  verify: "🧪",
  subagent: "🧭",
  todo: "✅",
  web_search: "🌐",
  web_fetch: "📥",
  load_skill: "🧩",
};

/** 消息操作区:从此处分支 / 回滚此轮修改 */
function TurnActions(props: {
  turn: Turn;
  disabled: boolean;
  onFork: (messageId: string) => void;
  onRollback: (messageId: string) => void;
}) {
  const id = props.turn.id || "";
  const files = props.turn.rollback_files || [];
  return (
    <div className="turn-actions">
      <button
        className="turn-action"
        onClick={() => props.onFork(id)}
        disabled={props.disabled}
        title="从这条消息创建新会话分支（原会话不受影响）"
      >
        从此处分支
      </button>
      {props.turn.role === "assistant" && files.length > 0 && (
        <button
          className="turn-action rollback"
          onClick={() => props.onRollback(id)}
          disabled={props.disabled}
          title={`回滚此轮修改的文件: ${files.join(", ")}`}
        >
          回滚此轮修改（{files.length}）
        </button>
      )}
    </div>
  );
}

/** 质量门禁结果徽章 + 可折叠详情(verify 工具或写入后自动检查) */
function VerifyCard({ part }: { part: VerifyPart }) {
  const state = part.skipped ? "已跳过" : part.ok ? "通过" : "未通过";
  return (
    <details
      className={`verify-card ${part.ok ? "ok" : "fail"}`}
      open={!part.ok && !part.skipped}
    >
      <summary>
        <span className="verify-badge">{`质量门禁 · ${state}`}</span>
        <span className="verify-source">
          {part.source === "auto"
            ? "写入后自动检查"
            : part.source === "command"
              ? "验收命令"
              : "verify 工具"}
        </span>
      </summary>
      <pre className="verify-summary">{part.summary || "(empty)"}</pre>
    </details>
  );
}

/** 子代理过程:折叠展示任务、摘要、产物与错误 */
function SubagentCard({ part }: { part: SubagentPart }) {
  const state = part.running ? "运行中…" : part.ok ? "完成" : "失败";
  return (
    <details className="subagent-card">
      <summary>
        <span className={`subagent-badge ${part.running ? "running" : part.ok ? "ok" : "fail"}`}>
          {`子代理 · ${state}`}
        </span>
        <span className="subagent-mode">{part.mode}</span>
        <span className="subagent-task">{part.task}</span>
      </summary>
      <div className="subagent-body">
        {part.error && <div className="subagent-error">{part.error}</div>}
        {part.summary && <pre className="subagent-summary">{part.summary}</pre>}
        {!!part.artifacts?.length && (
          <div className="subagent-artifacts">相关文件: {part.artifacts.join(", ")}</div>
        )}
        {part.elapsed !== undefined && (
          <div className="subagent-meta">耗时 {part.elapsed}s</div>
        )}
      </div>
    </details>
  );
}

/** 文件类工具结果按参数里的文件扩展名高亮(复用共享的 highlight.js 工具) */
function highlightToolResult(
  result: string,
  toolName: string,
  args: Record<string, unknown>,
): string | null {
  if (!["read", "write", "edit"].includes(toolName)) return null;
  const path = args.path;
  if (typeof path !== "string") return null;
  return highlightForPath(result, path);
}

/** 精简模式:把连续的工具调用折叠成一个可展开分组 */
function ToolGroup({ parts }: { parts: ToolPart[] }) {
  const active = parts.find((part) => part.running || part.awaiting);
  const suffix = active
    ? ` · ${active.name} ${active.awaiting ? "待审批" : "运行中"}`
    : "";
  return (
    <details className="tool-group">
      <summary>
        工具调用 {parts.length} 项{suffix}
      </summary>
      <div className="tool-group-body">
        {parts.map((part, index) => (
          <ToolCard key={part.id || index} part={part} />
        ))}
      </div>
    </details>
  );
}

/** 一次工具调用的卡片:图标 + 名称 + 参数 + 状态 + 可展开的输出(无复制按钮) */
function ToolCard({ part }: { part: ToolPart }) {
  const icon = TOOL_ICONS[part.name] ?? "⚙️";
  const summary = Object.values(part.args)
    .map((v) => String(v))
    .join(" · ");
  const highlighted = useMemo(
    () =>
      part.result === undefined
        ? null
        : highlightToolResult(part.result, part.name, part.args),
    [part.result, part.name, part.args],
  );

  return (
    <div
      className={`tool-card ${part.running ? "running" : ""} ${
        part.paused ? "paused" : ""
      } ${part.awaiting ? "awaiting" : ""} ${part.cancelled ? "cancelled" : ""}`}
    >
      <div className="tool-header">
        <span className="tool-icon">{icon}</span>
        <span className="tool-name">{part.name}</span>
        <span className="tool-args" title={summary}>
          {summary}
        </span>
        <span className="tool-status">
          {part.running ? (
            <span className="spinner" />
          ) : part.awaiting ? (
            "待审批"
          ) : part.paused ? (
            "已暂停"
          ) : part.cancelled ? (
            "已取消"
          ) : (
            "✓"
          )}
        </span>
      </div>
      {part.result !== undefined && (
        <details>
          <summary>输出</summary>
          {highlighted !== null ? (
            <pre className="tool-result hljs">
              <code dangerouslySetInnerHTML={{ __html: highlighted }} />
            </pre>
          ) : (
            <pre>{part.result}</pre>
          )}
        </details>
      )}
    </div>
  );
}
