import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// dev 模式将 /api 代理到 FastAPI 后端;生产构建产物由后端托管,无跨域问题
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": "http://127.0.0.1:8001",
    },
  },
  build: {
    rollupOptions: {
      output: {
        // 把 Markdown/高亮依赖闭包整体拆出,避免与 vendor 互相引用形成循环 chunk;
        // React 运行时单独成块便于长期缓存,也消除单 chunk 过大警告。
        manualChunks(id) {
          const norm = id.replace(/\\/g, "/");
          const marker = norm.lastIndexOf("node_modules/");
          if (marker < 0) return undefined;
          const rest = norm.slice(marker + "node_modules/".length);
          const parts = rest.split("/");
          const pkg = parts[0].startsWith("@") ? `${parts[0]}/${parts[1]}` : parts[0];
          if (pkg === "react" || pkg === "react-dom" || pkg === "scheduler") {
            return "react-vendor";
          }
          if (pkg === "highlight.js" || pkg === "lowlight" || pkg === "rehype-highlight") {
            return "highlight";
          }
          if (
            pkg === "react-markdown" ||
            pkg === "remark-gfm" ||
            pkg.startsWith("mdast-util") ||
            pkg.startsWith("micromark") ||
            pkg.startsWith("hast-util") ||
            pkg.startsWith("unist-util") ||
            pkg.startsWith("character-") ||
            pkg.startsWith("decode-named-") ||
            pkg.startsWith("parse-entities") ||
            pkg.startsWith("stringify-entities") ||
            pkg.startsWith("estree-util") ||
            new Set([
              "@ungap/structured-clone",
              "bail",
              "ccount",
              "comma-separated-tokens",
              "debug",
              "dequal",
              "devlop",
              "escape-string-regexp",
              "extend",
              "html-url-attributes",
              "inline-style-parser",
              "is-alphabetical",
              "is-alphanumerical",
              "is-decimal",
              "is-hexadecimal",
              "is-plain-obj",
              "longest-streak",
              "markdown-table",
              "ms",
              "property-information",
              "remark-parse",
              "remark-rehype",
              "remark-stringify",
              "space-separated-tokens",
              "style-to-object",
              "trim-lines",
              "trough",
              "unified",
              "vfile",
              "vfile-message",
              "zwitch",
            ]).has(pkg)
          ) {
            return "markdown";
          }
          return "vendor";
        },
      },
    },
  },
});
