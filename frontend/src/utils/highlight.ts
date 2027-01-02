/** 共享语法高亮工具:复用已安装的 highlight.js,供聊天代码块/工具结果/CodeDock 使用。 */

import hljs from "highlight.js/lib/common";

/** 文件扩展名 → highlight.js 语言(只映射常用类型,未知回退纯文本) */
const EXT_LANGUAGES: Record<string, string> = {
  py: "python",
  pyi: "python",
  ts: "typescript",
  tsx: "typescript",
  js: "javascript",
  jsx: "javascript",
  mjs: "javascript",
  cjs: "javascript",
  json: "json",
  css: "css",
  html: "xml",
  htm: "xml",
  xml: "xml",
  svg: "xml",
  md: "markdown",
  sh: "bash",
  bash: "bash",
  ps1: "powershell",
  yml: "yaml",
  yaml: "yaml",
  toml: "ini",
  java: "java",
  go: "go",
  rs: "rust",
  c: "c",
  h: "c",
  cpp: "cpp",
  hpp: "cpp",
  sql: "sql",
};

/** 根据文件路径取已注册的高亮语言;未知/不支持的扩展名返回 null */
export function languageForPath(path: string): string | null {
  const dot = path.lastIndexOf(".");
  if (dot < 0) return null;
  const ext = path.slice(dot + 1).toLowerCase();
  const language = EXT_LANGUAGES[ext];
  return language && hljs.getLanguage(language) ? language : null;
}

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

/** 把文本高亮成 HTML;无语言/失败时安全转义为纯文本 */
export function highlightText(text: string, language: string | null): string {
  if (language && hljs.getLanguage(language)) {
    try {
      return hljs.highlight(text, { language, ignoreIllegals: true }).value;
    } catch {
      // 高亮失败降级为纯文本
    }
  }
  return escapeHtml(text);
}

/** 按文件路径高亮;未知扩展名返回 null(调用方可回退纯文本渲染) */
export function highlightForPath(text: string, path: string): string | null {
  const language = languageForPath(path);
  return language ? highlightText(text, language) : null;
}
