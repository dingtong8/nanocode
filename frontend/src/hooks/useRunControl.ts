/** 对已经开始的运行做控制:人工审批的批准/拒绝、继续、停止、主动压缩上下文。 */

import {
  approveStream,
  compactStream,
  fetchSession,
  previewRollback,
  resumeStream,
  rollbackSession,
  stopRun,
} from "../api";
import type { AgentEvent } from "../api";
import { DEFAULT_CONTEXT } from "../constants";
import { createEventHandler } from "./useChatRun";
import type { ChatStore } from "./useChatStore";
import type { Part } from "../types";
import { resumePausedTurns } from "../utils/turns";

export type RunControl = {
  /** 批准或拒绝待审批的工具调用(bash / write / edit / MCP) */
  decide: (approved: boolean) => Promise<void>;
  /** 从 checkpoint 恢复被停止的运行 */
  resume: () => Promise<void>;
  /** 停止当前运行 */
  stop: () => Promise<void>;
  /** 主动压缩上下文(可填压缩重点,留空则整体压缩) */
  compact: () => Promise<void>;
  /** 回滚某条助手消息修改过的文件(冲突时二次确认强制回滚) */
  rollback: (messageId: string) => Promise<void>;
};

export function useRunControl(store: ChatStore, scrollToBottom: () => void): RunControl {
  /** 人工审批:批准或拒绝待审批的工具调用(bash / write / edit) */
  const decide = async (approved: boolean) => {
    const id = store.sessionIdRef.current;
    const request = store.approval;
    if (!id || !request || store.streaming || store.remoteRunning) return;
    store.setApproval(null);
    store.setBanner(null);
    store.setCanResume(false);
    store.setStopping(false);
    store.setStreaming(true);
    scrollToBottom(); // 用户主动操作:重新跟随到底部

    // 审批通过后工具才真正执行,后端会继续这一轮的后续步骤(新的助手回合)。
    // 待审批的卡片不清理:tool_end 会回来更新它的结果
    store.applyTurns([...store.turnsRef.current, { role: "assistant", parts: [] }]);

    const parts: Part[] = [];
    const abort = new AbortController();
    store.abortRef.current = abort;

    try {
      await approveStream(
        id,
        approved ? "approve" : "reject",
        request.id,
        createEventHandler(store, parts),
        abort.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        store.setBanner(`审批失败: ${(err as Error).message}`);
      }
    } finally {
      if (store.abortRef.current === abort) {
        store.abortRef.current = null;
        store.setStreaming(false);
        store.setStopping(false);
        await store.syncActiveSession(id);
        void store.refreshSessions();
      }
    }
  };

  /** 从 checkpoint 恢复被停止的运行 */
  const resume = async () => {
    if (store.streaming || store.remoteRunning || !store.canResume || store.approval) return;
    const id = store.sessionIdRef.current;
    if (!id) return;
    store.setBanner(null);
    store.setCanResume(false);
    store.setStopping(false);
    store.setStreaming(true);
    scrollToBottom(); // 用户主动操作:重新跟随到底部

    try {
      // 继续前先用 checkpoint 的真实历史对齐(补齐半截回答、避免重复卡片)
      const detail = await fetchSession(id);
      if (store.sessionIdRef.current !== id) return;
      if (!detail.can_resume) {
        store.applyTurns(detail.turns);
        store.applyDetail(detail);
        store.setCanResume(false);
        store.setStreaming(false);
        store.setBanner("没有可恢复的中断点");
        return;
      }
      if (detail.pending_approval) {
        // 挂起的是人工审批:交给弹窗处理,不要用 input=None 空转
        store.applyTurns(detail.turns);
        store.applyDetail(detail);
        store.setApproval(detail.pending_approval);
        store.setCanResume(true);
        store.setStreaming(false);
        return;
      }
      store.applyTurns([...resumePausedTurns(detail.turns), { role: "assistant", parts: [] }]);
      store.applyDetail(detail);
    } catch (err) {
      store.setStreaming(false);
      store.setBanner(`恢复失败: ${(err as Error).message}`);
      return;
    }

    const parts: Part[] = [];
    const abort = new AbortController();
    store.abortRef.current = abort;

    try {
      await resumeStream(id, createEventHandler(store, parts), abort.signal);
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        store.setBanner(`恢复失败: ${(err as Error).message}`);
      }
    } finally {
      if (store.abortRef.current === abort) {
        store.abortRef.current = null;
        store.setStreaming(false);
        store.setStopping(false);
        await store.syncActiveSession(id);
        void store.refreshSessions();
      }
    }
  };

  const stop = async () => {
    if (store.stopping) return;
    store.setStopping(true);
    try {
      await stopRun(store.sessionIdRef.current);
    } catch (err) {
      store.setStopping(false);
      store.setBanner(`停止失败: ${(err as Error).message}`);
    }
  };

  /** 主动压缩上下文:把旧消息换成摘要 */
  const compact = async () => {
    const id = store.sessionIdRef.current;
    if (!id || store.streaming || store.remoteRunning || store.compacting) return;
    if (store.canResume) {
      store.setBanner("该会话有未完成的任务，请先继续运行或停止后再压缩");
      return;
    }
    const focus = window.prompt("压缩重点（可留空）：例如「只保留与登录相关的改动」", "");
    if (focus === null) return; // 用户取消

    store.setBanner(null);
    store.setCompacting(true);
    const abort = new AbortController();
    store.abortRef.current = abort;
    try {
      await compactStream(
        id,
        focus.trim(),
        (event) => applyCompactEvent(store, event),
        abort.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        store.setBanner(`压缩失败: ${(err as Error).message}`);
      }
    } finally {
      if (store.abortRef.current === abort) {
        store.abortRef.current = null;
        store.setCompacting(false);
        // 压缩改写了 checkpoint 里的历史(删除旧消息),刷新界面与上下文条
        await store.syncActiveSession(id);
        void store.refreshSessions();
      }
    }
  };

  /** 回滚此轮修改:先预览受影响文件,冲突文件需确认强制/跳过,取消不改任何文件 */
  const rollback = async (messageId: string) => {
    const id = store.sessionIdRef.current;
    if (!id || !messageId || store.streaming || store.remoteRunning) return;
    let preview;
    try {
      preview = await previewRollback(id, messageId);
    } catch (err) {
      store.setBanner(`获取回滚信息失败: ${(err as Error).message}`);
      return;
    }
    if (preview.error || !preview.files || preview.files.length === 0) {
      store.setBanner(preview.error || "没有可回滚的文件记录");
      return;
    }
    const list = preview.files
      .map((file) => {
        const note =
          file.status === "conflict"
            ? "（后续已修改，冲突）"
            : file.status === "skipped"
              ? `（不支持快照: ${file.reason}）`
              : "";
        return `- ${file.path}${note}`;
      })
      .join("\n");
    if (!window.confirm(`确定回滚此轮修改？\n${list}`)) return;
    let force = false;
    if (preview.has_conflicts) {
      const conflicts = (preview.conflicts || []).join("\n");
      force = window.confirm(
        `以下文件在该轮之后又被修改（冲突）：\n${conflicts}\n\n` +
          "确定 = 强制回滚冲突文件；取消 = 不强制（可改为仅回滚其余文件）",
      );
      if (!force && !window.confirm("跳过冲突文件，仅回滚无冲突文件？")) return;
    }
    try {
      const result = await rollbackSession(id, messageId, force);
      if (result.error) {
        store.setBanner(result.error);
        return;
      }
      const suffix = result.notified_model ? "；结果已作为系统消息通知模型" : "";
      store.setBanner(`${result.message || "回滚完成"}${suffix}`);
      await store.syncActiveSession(id);
      void store.refreshSessions();
    } catch (err) {
      store.setBanner(`回滚失败: ${(err as Error).message}`);
    }
  };

  return { decide, resume, stop, compact, rollback };
}

/** 压缩流里的事件(只关心上下文占用与压缩结果) */
function applyCompactEvent(store: ChatStore, event: AgentEvent) {
  switch (event.type) {
    case "context":
      store.setContext((prev) => ({ ...(prev ?? DEFAULT_CONTEXT), ...event.context }));
      break;
    case "compacting":
      store.setBanner("正在压缩上下文…");
      break;
    case "compaction":
      store.setCompacting(false);
      if (event.skipped) {
        store.setBanner("历史太短，没有可压缩的内容");
      } else {
        store.setBanner(
          `已压缩 ${event.summarized} 条旧消息，保留最近 ${event.kept} 条` +
            `（上下文 ${event.tokens_before} → ${event.tokens_after} tokens）`,
        );
      }
      break;
    case "error":
      store.setBanner(event.content);
      break;
  }
}
