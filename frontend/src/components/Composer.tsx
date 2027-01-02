/** 输入区:附件预览 + 文本框(含 AI ghost 补全) + 添加图片 + 发送/停止按钮。 */

import { useLayoutEffect, useRef, useState } from "react";
import type { ClipboardEvent, DragEvent } from "react";
import { MAX_ATTACHMENTS } from "../constants";
import type { PendingImage } from "../hooks/useAttachments";
import { useInputCompletion } from "../hooks/useInputCompletion";

type Props = {
  input: string;
  setInput: (value: string) => void;
  images: PendingImage[];
  streaming: boolean;
  stopping: boolean;
  remoteRunning: boolean;
  fileInputRef: { current: HTMLInputElement | null };
  onPaste: (e: ClipboardEvent<HTMLTextAreaElement>) => void;
  onDrop: (e: DragEvent<HTMLElement>) => void;
  onPickFiles: (files: FileList | null) => void;
  onRemoveImage: (id: string) => void;
  onSend: () => void;
  onStop: () => void;
  evolution: boolean;
  /** 输入框 AI 补全开关(配置面板里可关闭) */
  completionEnabled: boolean;
  /** 少量上下文(最近助手回复),只用于补全语气,不进聊天历史 */
  completionContext: string;
  /** 当前会话 ID(可空),仅用于把输入补全调用归属到会话统计 */
  sessionId?: string;
};

export function Composer(props: Props) {
  const busy = props.streaming || props.remoteRunning;
  const canSend = (Boolean(props.input.trim()) || props.images.length > 0) && !props.remoteRunning;
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const ghostRef = useRef<HTMLDivElement>(null);
  const pendingCursorRef = useRef<number | null>(null);
  const [cursorAtEnd, setCursorAtEnd] = useState(true);
  // IME(拼音等)组合输入期间暂停补全请求,避免候选阶段跳出英文建议
  const [composing, setComposing] = useState(false);

  const completion = useInputCompletion(
    props.input,
    props.completionEnabled && !busy && props.images.length === 0 && cursorAtEnd && !composing,
    props.completionContext,
    props.sessionId ?? "",
  );

  const syncCursor = (el: HTMLTextAreaElement) => {
    const atEnd = el.selectionStart === el.value.length && el.selectionEnd === el.value.length;
    setCursorAtEnd(atEnd);
  };

  const acceptCompletion = () => {
    const text = completion.accept();
    if (!text) return;
    const next = props.input + text;
    pendingCursorRef.current = next.length;
    props.setInput(next);
    setCursorAtEnd(true);
  };

  // 接受补全后等受控 textarea 的值更新完成,再设置焦点与光标(文本结尾)
  useLayoutEffect(() => {
    const pos = pendingCursorRef.current;
    if (pos === null) return;
    const el = textareaRef.current;
    if (!el) return;
    pendingCursorRef.current = null;
    el.focus();
    el.setSelectionRange(pos, pos);
    el.scrollTop = el.scrollHeight;
    if (ghostRef.current) ghostRef.current.scrollTop = el.scrollTop;
  }, [props.input]);

  return (
    <footer
      className="composer"
      onDrop={props.onDrop}
      onDragOver={(e) => e.preventDefault()}
    >
      {props.evolution && (
        <div className="evolution-hint">
          ⚡ 自进化模式已开启：输入一条功能需求，Agent 会修改可进化层代码并自动验证 → 提交 / 回滚（失败即结束本轮）
        </div>
      )}
      {props.images.length > 0 && (
        <div className="attachments">
          {props.images.map((image) => (
            <div className="attachment" key={image.id}>
              <img src={image.url} alt={image.name} title={image.name} />
              <button
                className="attachment-remove"
                onClick={() => props.onRemoveImage(image.id)}
                title="移除这张图片"
                disabled={props.streaming}
              >
                ×
              </button>
            </div>
          ))}
        </div>
      )}
      <div className="composer-main">
        <div className="composer-input-wrap">
          <textarea
            ref={textareaRef}
            value={props.input}
            onChange={(e) => {
              props.setInput(e.target.value);
              syncCursor(e.target);
            }}
            onCompositionStart={() => {
              setComposing(true);
              completion.clear();
            }}
            onCompositionEnd={(e) => {
              setComposing(false);
              props.setInput(e.currentTarget.value);
              syncCursor(e.currentTarget);
            }}
            onPaste={props.onPaste}
            onScroll={(e) => {
              if (ghostRef.current) ghostRef.current.scrollTop = e.currentTarget.scrollTop;
            }}
            onKeyUp={(e) => syncCursor(e.currentTarget)}
            onClick={(e) => syncCursor(e.currentTarget)}
            onSelect={(e) => syncCursor(e.currentTarget)}
            onContextMenu={(e) => {
              // 右键接受 ghost 补全;没有补全/IME 组合中时保留原生行为
              if (!completion.text || composing) return;
              e.preventDefault();
              acceptCompletion();
            }}
            onKeyDown={(e) => {
              if (e.nativeEvent.isComposing || composing) return;
              if (e.key === "Tab" && !e.shiftKey && completion.text) {
                e.preventDefault();
                acceptCompletion();
                return;
              }
              if (e.key === "Escape" && completion.text) {
                e.preventDefault();
                completion.dismiss();
                return;
              }
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                props.onSend();
              }
            }}
            placeholder={
              props.remoteRunning
                ? "该会话正在后台运行…"
                : props.evolution
                  ? "输入进化目标（例如「在 xxx.py 末尾加一行注释」），Enter 发送"
                  : props.images.length > 0
                    ? "给图片补充说明（可留空），Enter 发送"
                    : "输入消息，Enter 发送，Shift+Enter 换行；可粘贴或拖拽图片"
            }
            rows={2}
            disabled={busy}
          />
          {completion.text && (
            <div className="composer-ghost" ref={ghostRef} aria-hidden="true">
              <span className="composer-ghost-input">{props.input}</span>
              <span className="composer-ghost-text">{completion.text}</span>
            </div>
          )}
        </div>
        <button
          className="attach-btn"
          onClick={() => props.fileInputRef.current?.click()}
          disabled={busy || props.images.length >= MAX_ATTACHMENTS}
          title={`添加图片（JPEG/PNG/GIF/WebP，最多 ${MAX_ATTACHMENTS} 张）`}
          aria-label="添加图片"
        >
          <svg
            width="16"
            height="16"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <path d="M10.8 4.2 5.4 9.6a1.7 1.7 0 0 0 2.4 2.4l5.4-5.4a2.8 2.8 0 0 0-4-4L3.8 7.8a3.8 3.8 0 0 0 5.4 5.4l4.2-4.2" />
          </svg>
        </button>
        <input
          ref={props.fileInputRef}
          type="file"
          accept="image/jpeg,image/png,image/gif,image/webp"
          multiple
          hidden
          onChange={(e) => {
            const files = e.target.files;
            e.target.value = ""; // 允许再次选同一个文件
            props.onPickFiles(files);
          }}
        />
        {props.streaming ? (
          <button className="stop-btn" onClick={props.onStop} disabled={props.stopping}>
            {props.stopping ? "正在停止…" : "■ 停止"}
          </button>
        ) : (
          <button className="send-btn" onClick={props.onSend} disabled={!canSend}>
            发送
          </button>
        )}
      </div>
    </footer>
  );
}
