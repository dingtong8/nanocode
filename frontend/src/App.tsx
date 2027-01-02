/** 页面装配:侧栏 + 顶栏 + 消息区 + 输入区 + 各类弹窗/抽屉。
 *  状态与动作在 hooks/ 里,视图在 components/ 里,这里只负责连线。 */

import { lazy, Suspense, useCallback, useMemo, useRef, useState } from "react";
import { ApprovalModal } from "./components/ApprovalModal";
import { ChatArea } from "./components/ChatArea";
import { Composer } from "./components/Composer";
import { HeaderBar } from "./components/HeaderBar";
import { Sidebar } from "./components/Sidebar";
import { JobsDrawer } from "./components/JobsDrawer";
import { WorkspacePicker } from "./components/WorkspacePicker";
import { useAppShell } from "./hooks/useAppShell";
import { useAttachments } from "./hooks/useAttachments";
import { useChatRun } from "./hooks/useChatRun";
import { useChatStore } from "./hooks/useChatStore";
import { useRunControl } from "./hooks/useRunControl";
import { useSessions } from "./hooks/useSessions";
import { groupByWorkspace } from "./utils/workspace";

// 懒加载面板:只在用户首次打开时才加载对应 chunk,不影响首屏
const CodeDock = lazy(() => import("./components/CodeDock"));
const UsageStats = lazy(() => import("./components/UsageStats"));

export default function App() {
  const store = useChatStore();
  const shell = useAppShell(store);
  const attachments = useAttachments(store.setBanner);
  const sessions = useSessions(store, attachments.clearImages, shell.scrollToBottom);
  const send = useChatRun(store, attachments.images, attachments.setImages, shell.scrollToBottom);
  const control = useRunControl(store, shell.scrollToBottom);

  // 后台任务(服务)抽屉:开关 + 角标计数(总数/运行中)
  const [showJobs, setShowJobs] = useState(false);
  const [jobCounts, setJobCounts] = useState({ total: 0, running: 0 });
  const [showSummary, setShowSummary] = useState(false);
  // 前端 UI 偏好(局部状态,不引入全局状态库):精简/详细、CodeDock、输入补全开关
  const [compactMode, setCompactMode] = useState(false);
  const [showCode, setShowCode] = useState(false);
  const [showStats, setShowStats] = useState(false);
  const [completionEnabled, setCompletionEnabled] = useState(true);
  const codeDirtyRef = useRef(false);
  const handleCodeDirty = useCallback((dirty: boolean) => {
    codeDirtyRef.current = dirty;
  }, []);

  /** 顶栏「代码」按钮:未保存修改时关闭也要确认(与面板内 × 一致) */
  const toggleCode = () => {
    if (showCode) {
      if (codeDirtyRef.current && !window.confirm("当前文件有未保存修改，确定关闭代码面板？")) {
        return;
      }
      setShowCode(false);
    } else {
      setShowCode(true);
    }
  };

  // 补全只带最近一段助手回复做语气上下文,不写入聊天历史
  const completionContext = useMemo(() => {
    for (let i = store.turns.length - 1; i >= 0; i -= 1) {
      const turn = store.turns[i];
      if (turn.role !== "assistant") continue;
      const text = turn.parts
        .map((part) => (part.kind === "text" ? part.text : ""))
        .join("")
        .trim();
      if (text) return text.slice(-1200);
    }
    return "";
  }, [store.turns]);

  // 侧栏的会话按工作区归拢(当前工作区排最前)
  const groups = useMemo(
    () => groupByWorkspace(store.sessions, shell.currentWorkspace, shell.defaultWorkspace),
    [store.sessions, shell.currentWorkspace, shell.defaultWorkspace],
  );

  const toggleGroup = (path: string) =>
    store.setCollapsedGroups((cur) => ({ ...cur, [path]: !cur[path] }));

  return (
    <div className="app">
      <Sidebar
        groups={groups}
        sessionsCount={store.sessions.length}
        currentWorkspace={shell.currentWorkspace}
        sessionId={store.sessionId}
        streaming={store.streaming}
        remoteRunning={store.remoteRunning}
        collapsedGroups={store.collapsedGroups}
        onToggleGroup={toggleGroup}
        onOpenWorkspace={() => sessions.setShowWorkspace(true)}
        onNewSession={() => void sessions.newSession()}
        onOpenSession={(id) => void sessions.openSession(id)}
        onRemoveSession={(id) => void sessions.removeSession(id)}
        config={shell.config}
        showConfig={shell.showConfig}
        onToggleConfig={() => shell.setShowConfig((v) => !v)}
        onCloseConfig={() => shell.setShowConfig(false)}
        onConfigChange={shell.setConfig}
        completionEnabled={completionEnabled}
        onToggleCompletion={() => setCompletionEnabled((v) => !v)}
      />

      <div className="main">
        <HeaderBar
          config={shell.config}
          onOpenConfig={() => shell.setShowConfig(true)}
          jobCounts={jobCounts}
          jobsOpen={showJobs}
          onToggleJobs={() => setShowJobs((v) => !v)}
          sessionId={store.sessionId}
          context={store.context}
          compacting={store.compacting}
          compaction={store.compaction}
          summary={store.summary}
          showSummary={showSummary}
          onToggleSummary={() => setShowSummary((v) => !v)}
          onCompact={() => void control.compact()}
          compactDisabled={store.streaming || store.remoteRunning}
          approvalRequired={store.approvalRequired}
          onToggleApproval={() => void sessions.toggleApproval()}
          approvalPending={store.approval !== null}
          approvalSaving={sessions.approvalSaving}
          evolution={store.evolution}
          onToggleEvolution={() => void sessions.toggleEvolution()}
          evolutionDisabled={store.streaming || store.remoteRunning}
          reasoningEffort={store.reasoningEffort}
          onChangeReasoning={(next) => void sessions.changeReasoning(next)}
          remoteRunning={store.remoteRunning}
          compactMode={compactMode}
          onToggleCompact={() => setCompactMode((v) => !v)}
          codeOpen={showCode}
          onToggleCode={toggleCode}
          statsOpen={showStats}
          onToggleStats={() => setShowStats((v) => !v)}
        />

        <ChatArea
          turns={store.turns}
          streaming={store.streaming}
          canResume={store.canResume}
          remoteRunning={store.remoteRunning}
          approvalPending={store.approval !== null}
          banner={store.banner}
          chatRef={shell.chatRef}
          onScroll={shell.onChatScroll}
          onResume={() => void control.resume()}
          compactMode={compactMode}
          onFork={(messageId) => void sessions.forkFrom(messageId)}
          onRollback={(messageId) => void control.rollback(messageId)}
          actionsDisabled={store.streaming || store.remoteRunning}
        />

        <Composer
          input={store.input}
          setInput={(value) => store.setInput(value)}
          images={attachments.images}
          streaming={store.streaming}
          stopping={store.stopping}
          remoteRunning={store.remoteRunning}
          fileInputRef={attachments.fileInputRef}
          onPaste={attachments.onPaste}
          onDrop={attachments.onDrop}
          onPickFiles={attachments.onPickFiles}
          onRemoveImage={attachments.removeImage}
          onSend={() => void send()}
          onStop={() => void control.stop()}
          evolution={store.evolution}
          completionEnabled={completionEnabled}
          completionContext={completionContext}
          sessionId={store.sessionId}
        />
      </div>

      {store.approval && (
        <ApprovalModal
          request={store.approval}
          busy={store.streaming}
          onDecide={(approved) => void control.decide(approved)}
        />
      )}

      {sessions.showWorkspace && (
        <WorkspacePicker
          current={shell.currentWorkspace}
          defaultPath={shell.defaultWorkspace}
          target={store.sessionId ? "session" : "new"}
          busy={store.streaming || store.remoteRunning}
          onPick={(path) => void sessions.pickWorkspace(path)}
          onClose={() => sessions.setShowWorkspace(false)}
        />
      )}

      <JobsDrawer
        open={showJobs}
        sessionId={store.sessionId}
        onCounts={setJobCounts}
        onClose={() => setShowJobs(false)}
      />

      {showCode && (
        <Suspense
          fallback={<aside className="codedock codedock-loading">加载代码查看器…</aside>}
        >
          <CodeDock
            workspace={shell.currentWorkspace}
            onClose={() => setShowCode(false)}
            onDirtyChange={handleCodeDirty}
          />
        </Suspense>
      )}

      {showStats && (
        <Suspense
          fallback={
            <div className="stats-page-overlay">
              <div className="stats-page stats-empty">加载统计页面…</div>
            </div>
          }
        >
          <UsageStats sessionId={store.sessionId} onClose={() => setShowStats(false)} />
        </Suspense>
      )}
    </div>
  );
}
