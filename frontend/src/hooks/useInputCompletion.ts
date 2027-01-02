/** 输入框 AI 补全:防抖请求 + 可取消 + 超时静默失败,返回 ghost text(不改 textarea 值)。 */

import { useEffect, useRef, useState } from "react";
import { fetchInputCompletion } from "../api";
import {
  COMPLETION_DEBOUNCE_MS,
  COMPLETION_MAX_CHARS,
  COMPLETION_MIN_CHARS,
  COMPLETION_TIMEOUT_MS,
} from "../constants";

type Suggestion = { input: string; text: string };

export function useInputCompletion(
  input: string,
  enabled: boolean,
  context: string,
  sessionId = "",
) {
  const [suggestion, setSuggestion] = useState<Suggestion | null>(null);
  // Esc 取消后,同一份输入不再重复请求;输入变化后恢复
  const dismissedRef = useRef("");

  useEffect(() => {
    setSuggestion(null);
    if (!enabled || input.trim().length < COMPLETION_MIN_CHARS) return;
    if (dismissedRef.current === input) return;

    const controller = new AbortController();
    let timeout: number | null = null;
    const timer = window.setTimeout(() => {
      timeout = window.setTimeout(() => controller.abort(), COMPLETION_TIMEOUT_MS);
      void fetchInputCompletion(input, context, controller.signal, sessionId)
        .then((value) => {
          if (controller.signal.aborted || !value) return;
          // ghost text 只显示首行,避免覆盖层错位
          const line = (value.split(/\r?\n/)[0] ?? "").slice(0, COMPLETION_MAX_CHARS);
          if (line) setSuggestion({ input, text: line });
        })
        .finally(() => {
          if (timeout !== null) window.clearTimeout(timeout);
        });
    }, COMPLETION_DEBOUNCE_MS);

    return () => {
      window.clearTimeout(timer);
      if (timeout !== null) window.clearTimeout(timeout);
      controller.abort(); // 继续输入/新请求/组件卸载:取消上一个请求
    };
  }, [input, enabled, context, sessionId]);

  // 只展示与当前输入匹配的补全,避免继续输入时残留上一份 ghost
  const text = suggestion && suggestion.input === input ? suggestion.text : "";

  const accept = (): string => {
    const value = text;
    setSuggestion(null);
    return value;
  };

  const dismiss = () => {
    dismissedRef.current = input;
    setSuggestion(null);
  };

  /** IME 组合开始等场景:只清掉当前 ghost,不把输入记为已 Esc 忽略(组合结束后可恢复) */
  const clear = () => setSuggestion(null);

  return { text, accept, dismiss, clear };
}
