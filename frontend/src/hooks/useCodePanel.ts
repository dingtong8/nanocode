/** CodeDock 的数据与动作:文件树懒加载、读文件、编辑保存(防重)、Python 符号补全。 */

import { useCallback, useEffect, useRef, useState } from "react";
import { fetchCodeTree, fetchPythonSymbols, readCodeFile, saveCodeFile } from "../api";
import type { CodeTreeEntry } from "../api";

export type TreeMeta = { truncated: boolean; total: number };

export function useCodePanel(workspace: string) {
  const [rootEntries, setRootEntries] = useState<CodeTreeEntry[]>([]);
  const [children, setChildren] = useState<Record<string, CodeTreeEntry[]>>({});
  const [treeMeta, setTreeMeta] = useState<Record<string, TreeMeta>>({});
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [treeError, setTreeError] = useState<string | null>(null);
  const [treeLoading, setTreeLoading] = useState(false);

  const [selected, setSelected] = useState("");
  const [content, setContent] = useState("");
  const [savedContent, setSavedContent] = useState("");
  const [fileLoading, setFileLoading] = useState(false);
  const [fileError, setFileError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [savedNotice, setSavedNotice] = useState("");
  const [symbols, setSymbols] = useState<string[]>([]);

  const savingRef = useRef(false);
  const dirty = selected !== "" && content !== savedContent;
  const isPython = selected.toLowerCase().endsWith(".py");

  const loadRoot = useCallback(async () => {
    setTreeLoading(true);
    setTreeError(null);
    try {
      const result = await fetchCodeTree(workspace, "");
      setRootEntries(result.entries);
      setTreeMeta((cur) => ({
        ...cur,
        "": { truncated: result.truncated, total: result.total },
      }));
    } catch (err) {
      setTreeError((err as Error).message);
      setRootEntries([]);
    } finally {
      setTreeLoading(false);
    }
  }, [workspace]);

  // 切换工作区:重置文件树与打开的文件
  useEffect(() => {
    setExpanded({});
    setChildren({});
    setTreeMeta({});
    setSelected("");
    setContent("");
    setSavedContent("");
    setFileError(null);
    setSaveError(null);
    setSavedNotice("");
    setSymbols([]);
    void loadRoot();
  }, [loadRoot]);

  const toggleDir = async (path: string) => {
    if (expanded[path]) {
      setExpanded((cur) => ({ ...cur, [path]: false }));
      return;
    }
    setExpanded((cur) => ({ ...cur, [path]: true }));
    if (children[path]) return; // 已经加载过,直接用缓存
    try {
      const result = await fetchCodeTree(workspace, path);
      setChildren((cur) => ({ ...cur, [path]: result.entries }));
      setTreeMeta((cur) => ({
        ...cur,
        [path]: { truncated: result.truncated, total: result.total },
      }));
    } catch (err) {
      setTreeError((err as Error).message);
    }
  };

  /** 打开文件;有未保存修改时先确认,避免丢编辑 */
  const openFile = async (path: string) => {
    if (path === selected && !fileError) return;
    if (dirty && !window.confirm("当前文件有未保存修改，放弃并切换文件？")) return;
    setFileLoading(true);
    setFileError(null);
    setSaveError(null);
    setSavedNotice("");
    setSymbols([]);
    try {
      const file = await readCodeFile(workspace, path);
      setSelected(file.path || path);
      setContent(file.content);
      setSavedContent(file.content);
    } catch (err) {
      // 过大/二进制/读取失败:显示错误,不保留上一个文件的内容
      setSelected(path);
      setContent("");
      setSavedContent("");
      setFileError((err as Error).message);
    } finally {
      setFileLoading(false);
    }
  };

  const editContent = (next: string) => {
    setContent(next);
    setSaveError(null);
    setSavedNotice("");
  };

  /** 保存当前文件:防重复提交,失败保留本地内容并给出可读错误 */
  const save = useCallback(async () => {
    if (!selected || !dirty || savingRef.current) return;
    savingRef.current = true;
    setSaving(true);
    setSaveError(null);
    setSavedNotice("");
    const snapshot = content;
    try {
      await saveCodeFile(workspace, selected, snapshot);
      setSavedContent(snapshot);
      setSavedNotice("已保存");
    } catch (err) {
      setSaveError((err as Error).message);
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  }, [workspace, selected, content, dirty]);

  // Python 文件:编辑停顿后刷新当前文件符号(ast 在后端解析)
  useEffect(() => {
    if (!selected || !isPython || fileError) {
      setSymbols([]);
      return;
    }
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      void fetchPythonSymbols(content, controller.signal).then((list) => {
        if (!controller.signal.aborted) setSymbols(list);
      });
    }, 400);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [selected, content, isPython, fileError]);

  return {
    rootEntries,
    children,
    treeMeta,
    expanded,
    treeError,
    treeLoading,
    refresh: loadRoot,
    toggleDir,
    selected,
    openFile,
    content,
    editContent,
    dirty,
    isPython,
    fileLoading,
    fileError,
    saving,
    saveError,
    savedNotice,
    save,
    symbols,
  };
}
