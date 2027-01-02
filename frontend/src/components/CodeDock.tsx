/** CodeDock:右侧代码面板(懒加载)—— 文件树(含隐藏文件)+ 高亮编辑 + 保存 + Python 符号补全。 */

import { useDeferredValue, useEffect, useMemo, useRef, useState } from "react";
import type { KeyboardEvent, PointerEvent as ReactPointerEvent } from "react";
import type { CodeTreeEntry } from "../api";
import { useCodePanel } from "../hooks/useCodePanel";
import type { TreeMeta } from "../hooks/useCodePanel";
import { highlightText, languageForPath } from "../utils/highlight";

type Props = {
  workspace: string;
  onClose: () => void;
  /** 未保存状态变化通知外层(顶栏按钮关闭面板时也要确认) */
  onDirtyChange: (dirty: boolean) => void;
};

export default function CodeDock({ workspace, onClose, onDirtyChange }: Props) {
  const panel = useCodePanel(workspace);
  const [width, setWidth] = useState(520);
  const [showHidden, setShowHidden] = useState(true);
  const [word, setWord] = useState("");
  const suppressRef = useRef(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const highlightRef = useRef<HTMLPreElement>(null);

  // 编辑时高亮延后到低优先级更新,不阻塞输入;内容/路径不变时 useMemo 不重复解析
  const deferredContent = useDeferredValue(panel.content);
  const language = useMemo(() => languageForPath(panel.selected), [panel.selected]);
  const highlighted = useMemo(() => {
    // 末尾换行补一个空格,让高亮层高度与 textarea 的末尾空行一致
    const source = deferredContent.endsWith("\n") ? deferredContent + " " : deferredContent;
    return highlightText(source, language);
  }, [deferredContent, language]);

  useEffect(() => {
    onDirtyChange(panel.dirty);
  }, [panel.dirty, onDirtyChange]);

  useEffect(() => {
    const el = textareaRef.current;
    const pre = highlightRef.current;
    if (el && pre) {
      pre.scrollTop = el.scrollTop;
      pre.scrollLeft = el.scrollLeft;
    }
  }, [panel.content, panel.selected, highlighted]);

  const suggestions =
    panel.isPython && word.length >= 1
      ? panel.symbols
          .filter((symbol) => symbol.startsWith(word) && symbol !== word)
          .slice(0, 8)
      : [];
  const rootMeta = panel.treeMeta[""];
  const rootVisibleCount = showHidden
    ? panel.rootEntries.length
    : panel.rootEntries.filter((entry) => !entry.name.startsWith(".")).length;

  // 面板左缘拖动调整宽度(限制在合理范围内,避免把聊天区挤没)
  const startResize = (e: ReactPointerEvent) => {
    e.preventDefault();
    const startX = e.clientX;
    const startWidth = width;
    const move = (event: PointerEvent) => {
      const max = Math.max(360, window.innerWidth - 320);
      setWidth(Math.min(Math.max(startWidth + startX - event.clientX, 340), max));
    };
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  };

  const requestClose = () => {
    if (panel.dirty && !window.confirm("当前文件有未保存修改，确定关闭代码面板？")) return;
    onClose();
  };

  const syncHighlightScroll = (el: HTMLTextAreaElement) => {
    const pre = highlightRef.current;
    if (!pre) return;
    pre.scrollTop = el.scrollTop;
    pre.scrollLeft = el.scrollLeft;
  };

  const updateWord = (el: HTMLTextAreaElement) => {
    if (suppressRef.current) return;
    const before = el.value.slice(0, el.selectionStart);
    const match = before.match(/[A-Za-z_][A-Za-z0-9_]*$/);
    setWord(match ? match[0] : "");
  };

  /** 把光标处的当前单词替换成补全符号 */
  const insertSymbol = (symbol: string) => {
    const el = textareaRef.current;
    if (!el) return;
    const start = el.selectionStart;
    const end = el.selectionEnd;
    const before = el.value.slice(0, start);
    const match = before.match(/[A-Za-z_][A-Za-z0-9_]*$/);
    const wordStart = match ? start - match[0].length : start;
    const next = el.value.slice(0, wordStart) + symbol + el.value.slice(end);
    panel.editContent(next);
    suppressRef.current = true; // 接受后不立刻重新弹出建议,继续输入时恢复
    setWord("");
    const cursor = wordStart + symbol.length;
    window.requestAnimationFrame(() => {
      el.focus();
      el.setSelectionRange(cursor, cursor);
    });
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      void panel.save();
      return;
    }
    if (e.key === "Escape" && suggestions.length > 0) {
      e.preventDefault();
      suppressRef.current = true;
      setWord("");
      return;
    }
    if (e.key === "Tab" && !e.shiftKey) {
      e.preventDefault();
      if (suggestions.length > 0) {
        insertSymbol(suggestions[0]);
      } else {
        // 没有补全建议时 Tab 插入两个空格,不把焦点移出编辑器
        const el = e.currentTarget;
        const start = el.selectionStart;
        const end = el.selectionEnd;
        const next = el.value.slice(0, start) + "  " + el.value.slice(end);
        panel.editContent(next);
        suppressRef.current = true;
        window.requestAnimationFrame(() => el.setSelectionRange(start + 2, start + 2));
      }
    }
  };

  return (
    <aside className="codedock" style={{ width }} aria-label="代码查看器">
      <div
        className="codedock-resize"
        onPointerDown={startResize}
        title="拖动调整面板宽度"
      />
      <div className="codedock-head">
        <span className="codedock-title">代码面板</span>
        <span className="codedock-workspace" title={workspace || "默认工作区"}>
          {workspace || "默认工作区"}
        </span>
        <button
          className="codedock-head-btn"
          onClick={() => void panel.refresh()}
          disabled={panel.treeLoading}
          title="刷新文件树"
        >
          刷新
        </button>
        <button className="codedock-close" onClick={requestClose} title="关闭代码面板">
          ×
        </button>
      </div>

      <div className="codedock-body">
        <div className="codedock-tree">
          <div className="codedock-tree-toolbar">
            <label
              className="codedock-hidden-toggle"
              title="显示以 . 开头的文件和目录（如 .env、.gitignore）"
            >
              <input
                type="checkbox"
                checked={showHidden}
                onChange={(e) => setShowHidden(e.target.checked)}
              />
              <span>显示隐藏文件</span>
            </label>
          </div>
          {panel.treeError && <div className="codedock-tree-error">{panel.treeError}</div>}
          {panel.treeLoading && panel.rootEntries.length === 0 && (
            <div className="codedock-empty">读取中…</div>
          )}
          {!panel.treeLoading && !panel.treeError && rootVisibleCount === 0 && (
            <div className="codedock-empty">
              {panel.rootEntries.length > 0 ? "没有可见文件（已隐藏点文件）" : "这个目录是空的"}
            </div>
          )}
          <TreeNodes
            entries={panel.rootEntries}
            depth={0}
            showHidden={showHidden}
            expanded={panel.expanded}
            childrenMap={panel.children}
            treeMeta={panel.treeMeta}
            selected={panel.selected}
            onToggleDir={(path) => void panel.toggleDir(path)}
            onOpenFile={(path) => void panel.openFile(path)}
          />
          {rootMeta?.truncated && (
            <div className="codedock-tree-note">
              仅显示前 {panel.rootEntries.length} 项（共 {rootMeta.total} 项）
            </div>
          )}
        </div>

        <div className="codedock-editor-pane">
          <div className="codedock-file-bar">
            <span className="codedock-path" title={panel.selected}>
              {panel.selected || "未选择文件"}
            </span>
            {panel.dirty && <span className="codedock-dirty">● 未保存</span>}
            {panel.protectedPath && (
              <span
                className="codedock-status"
                title="项目受保护路径：Agent 工具禁止修改；保存时会要求你本人再次确认"
              >
                受保护路径
              </span>
            )}
            <span
              className={`codedock-status ${panel.saveError ? "error" : ""}`}
              title={panel.saveError || panel.savedNotice}
            >
              {panel.saving
                ? "保存中…"
                : panel.saveError
                  ? panel.saveError
                  : panel.savedNotice}
            </span>
            <button
              className="codedock-save"
              onClick={() => void panel.save()}
              disabled={!panel.dirty || panel.saving}
              title="保存 (Ctrl+S)"
            >
              {panel.saving ? "保存中…" : "保存"}
            </button>
          </div>

          {panel.conflict && (
            <div className="codedock-conflict" role="alert">
              <div>{panel.conflict.message}</div>
              <div className="codedock-conflict-actions">
                <button
                  className="codedock-head-btn"
                  onClick={panel.reloadConflict}
                  disabled={panel.conflict.currentContent === null}
                  title="放弃本地编辑，加载磁盘上的最新内容"
                >
                  重新加载远端
                </button>
                <button
                  className="codedock-head-btn"
                  onClick={() => void panel.overwriteConflict()}
                  disabled={panel.saving || !panel.conflict.currentHash}
                  title="保留本地编辑，确认后覆盖磁盘上的新版本"
                >
                  用本地覆盖
                </button>
              </div>
              {panel.conflict.currentContent !== null && (
                <details className="codedock-conflict-compare">
                  <summary>比较：查看远端内容</summary>
                  <pre>{panel.conflict.currentContent}</pre>
                </details>
              )}
            </div>
          )}

          {panel.fileLoading ? (
            <div className="codedock-empty">读取中…</div>
          ) : panel.fileError ? (
            <div className="codedock-file-error">{panel.fileError}</div>
          ) : panel.selected ? (
            <div className="codedock-editor-wrap">
              <pre className="codedock-highlight hljs" aria-hidden="true" ref={highlightRef}>
                <code dangerouslySetInnerHTML={{ __html: highlighted }} />
              </pre>
              <textarea
                ref={textareaRef}
                className="codedock-editor"
                value={panel.content}
                wrap="off"
                spellCheck={false}
                onChange={(e) => {
                  suppressRef.current = false;
                  panel.editContent(e.target.value);
                  updateWord(e.currentTarget);
                }}
                onScroll={(e) => syncHighlightScroll(e.currentTarget)}
                onKeyDown={onKeyDown}
                onKeyUp={(e) => updateWord(e.currentTarget)}
                onClick={(e) => updateWord(e.currentTarget)}
              />
              {suggestions.length > 0 && (
                <div className="codedock-suggest" role="listbox" aria-label="符号补全">
                  <span className="codedock-suggest-label">补全</span>
                  {suggestions.map((symbol, index) => (
                    <button
                      key={symbol}
                      className={`codedock-suggest-item ${index === 0 ? "active" : ""}`}
                      onMouseDown={(e) => {
                        e.preventDefault();
                        insertSymbol(symbol);
                      }}
                      title="Tab 接受"
                    >
                      {symbol}
                    </button>
                  ))}
                  <span className="codedock-suggest-hint">Tab 接受 · Esc 关闭</span>
                </div>
              )}
            </div>
          ) : (
            <div className="codedock-empty">从左侧文件树选择文件查看或编辑</div>
          )}
        </div>
      </div>
    </aside>
  );
}

type TreeProps = {
  entries: CodeTreeEntry[];
  depth: number;
  showHidden: boolean;
  expanded: Record<string, boolean>;
  childrenMap: Record<string, CodeTreeEntry[]>;
  treeMeta: Record<string, TreeMeta>;
  selected: string;
  onToggleDir: (path: string) => void;
  onOpenFile: (path: string) => void;
};

/** 文件树节点(目录展开时懒加载子项;点文件默认由 showHidden 控制显示/隐藏) */
function TreeNodes(props: TreeProps) {
  const { entries, depth, showHidden, expanded, childrenMap, treeMeta, selected } = props;
  const visible = showHidden
    ? entries
    : entries.filter((entry) => !entry.name.startsWith("."));
  return (
    <>
      {visible.map((entry) => {
        const isDir = entry.type === "dir";
        const open = isDir && Boolean(expanded[entry.path]);
        const nested = isDir && open ? childrenMap[entry.path] : undefined;
        const meta = treeMeta[entry.path];
        return (
          <div key={entry.path} className="codedock-node">
            <button
              className={`codedock-row ${isDir ? "dir" : "file"} ${
                !isDir && selected === entry.path ? "selected" : ""
              }`}
              style={{ paddingLeft: 8 + depth * 14 }}
              onClick={() =>
                isDir ? props.onToggleDir(entry.path) : props.onOpenFile(entry.path)
              }
              title={entry.path}
            >
              <span className="codedock-row-icon">
                {isDir ? (open ? "▾" : "▸") : "·"}
              </span>
              <span className="codedock-row-name">
                {isDir ? "📁" : "📄"} {entry.name}
              </span>
            </button>
            {isDir && open && nested === undefined && (
              <div className="codedock-tree-loading" style={{ paddingLeft: 20 + depth * 14 }}>
                加载中…
              </div>
            )}
            {isDir && open && nested && nested.length === 0 && (
              <div className="codedock-tree-loading" style={{ paddingLeft: 20 + depth * 14 }}>
                (空目录)
              </div>
            )}
            {isDir && open && nested && nested.length > 0 && (
              <TreeNodes {...props} entries={nested} depth={depth + 1} />
            )}
            {isDir && open && nested && meta?.truncated && (
              <div className="codedock-tree-note" style={{ paddingLeft: 20 + depth * 14 }}>
                仅显示前 {nested.length} 项（共 {meta.total} 项）
              </div>
            )}
          </div>
        );
      })}
    </>
  );
}
