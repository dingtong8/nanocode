// 前端组件/产物冒烟:不依赖 Playwright/Cypress/jsdom,用已有 esbuild + react-dom/server
// 渲染 HeaderBar / Composer / CodeDock,再检查 dist 产物与懒加载 chunk。
// 由 `nanocode_core.agent.acceptance.run_ui_smoke()` 调用(先执行 npm run build)。

import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "..");
const frontend = path.join(root, "frontend");
const checks = [];

function record(name, ok, detail = "") {
  checks.push({ name, ok: Boolean(ok), detail: String(detail).slice(0, 600) });
}

async function main() {
  const requireFromFrontend = createRequire(path.join(frontend, "package.json"));
  const esbuild = requireFromFrontend("esbuild");

  const outDir = path.join(root, "data", "_ui_smoke_tmp");
  fs.rmSync(outDir, { recursive: true, force: true });
  fs.mkdirSync(outDir, { recursive: true });
  const outFile = path.join(outDir, "entry.cjs");
  try {
    await esbuild.build({
      entryPoints: [path.join(here, "ui_smoke_entry.tsx")],
      outfile: outFile,
      bundle: true,
      format: "cjs",
      platform: "node",
      jsx: "automatic",
      loader: { ".css": "empty" },
      nodePaths: [path.join(frontend, "node_modules")],
      define: { "process.env.NODE_ENV": '"production"' },
      logLevel: "silent",
    });
    const mod = createRequire(import.meta.url)(outFile);
    if (typeof mod.runSmoke !== "function") {
      throw new Error("ui_smoke_entry.tsx does not export runSmoke()");
    }
    for (const item of await mod.runSmoke()) {
      record(item.name, item.ok, item.detail);
    }
  } finally {
    fs.rmSync(outDir, { recursive: true, force: true });
  }

  // 构建产物:首屏不预加载 CodeDock chunk;chunk 内含编辑器/高亮/隐藏文件开关
  const indexFile = path.join(frontend, "dist", "index.html");
  const assetsDir = path.join(frontend, "dist", "assets");
  record("dist/index.html exists", fs.existsSync(indexFile), indexFile);
  if (fs.existsSync(indexFile)) {
    const html = fs.readFileSync(indexFile, "utf8");
    record(
      "dist/index.html does not preload CodeDock chunk",
      !html.includes("CodeDock-"),
      "dynamic import stays out of first-screen HTML",
    );
  }
  const composerSource = path.join(frontend, "src", "components", "Composer.tsx");
  const composerText = fs.existsSync(composerSource)
    ? fs.readFileSync(composerSource, "utf8")
    : "";
  const imeNeedles = [
    "onCompositionStart",
    "onCompositionEnd",
    "isComposing",
    "setSelectionRange",
    "useLayoutEffect",
    "completion.clear",
  ];
  const imeMissing = imeNeedles.filter((needle) => !composerText.includes(needle));
  record(
    "Composer guards IME composition and restores cursor after accept",
    composerText.length > 0 && imeMissing.length === 0,
    imeMissing.length ? `missing: ${imeMissing.join(", ")}` : "composition + cursor hooks present",
  );

  const readFrontend = (...parts) => {
    const file = path.join(frontend, "src", ...parts);
    return fs.existsSync(file) ? fs.readFileSync(file, "utf8") : "";
  };
  const sessionsText = readFrontend("hooks", "useSessions.ts");
  const apiText = readFrontend("api.ts");
  const shellText = readFrontend("hooks", "useAppShell.ts");
  const approvalNeedles = [
    [sessionsText, "setApprovalMode(id, next)"],
    [sessionsText, "saved.approval_required"],
    [sessionsText, "store.setApprovalRequired(previous)"],
    [sessionsText, "切换审批开关失败"],
    [apiText, "data.ok === false"],
    [shellText, "pending_approval"],
    [shellText, "online"],
    [shellText, "visibilitychange"],
  ];
  const approvalMissing = approvalNeedles
    .filter(([source, needle]) => !source.includes(needle))
    .map(([, needle]) => needle);
  record(
    "approval switch syncs with backend and reconciles pending approval",
    approvalMissing.length === 0,
    approvalMissing.length ? `missing: ${approvalMissing.join(", ")}` : "sync + reconcile hooks present",
  );

  const codePanelText = readFrontend("hooks", "useCodePanel.ts");
  const codeDockText = readFrontend("components", "CodeDock.tsx");
  const codeConflictNeedles = [
    [codePanelText, "baseHash"],
    [codePanelText, "CodeApiError"],
    [codePanelText, 'err.code === "conflict"'],
    [codePanelText, "reloadConflict"],
    [codePanelText, "overwriteConflict"],
    [apiText, "confirm_protected"],
    [codeDockText, "重新加载远端"],
    [codeDockText, "用本地覆盖"],
    [codeDockText, "比较：查看远端内容"],
    [codeDockText, "受保护路径"],
  ];
  const codeConflictMissing = codeConflictNeedles
    .filter(([source, needle]) => !String(source).includes(needle))
    .map(([, needle]) => needle);
  record(
    "CodeDock save conflict UI and protected confirmation hooks",
    codeConflictMissing.length === 0,
    codeConflictMissing.length
      ? `missing: ${codeConflictMissing.join(", ")}`
      : "conflict reload/overwrite/compare + protected confirm present",
  );

  const chunks = fs.existsSync(assetsDir)
    ? fs.readdirSync(assetsDir).filter((name) => /^CodeDock-.*\.js$/.test(name))
    : [];
  record("CodeDock lazy chunk exists", chunks.length > 0, chunks.join(", "));
  if (chunks.length > 0) {
    const text = fs.readFileSync(path.join(assetsDir, chunks[0]), "utf8");
    const needles = ["codedock-editor", "codedock-highlight", "显示隐藏文件"];
    const missing = needles.filter((needle) => !text.includes(needle));
    record(
      "CodeDock chunk contains editor/highlight/hidden toggle",
      missing.length === 0,
      missing.length ? `missing: ${missing.join(", ")}` : `size=${text.length}`,
    );
  }

  const ok = checks.every((item) => item.ok);
  process.stdout.write(`${JSON.stringify({ ok, checks })}\n`);
  if (!ok) process.exitCode = 1;
}

main().catch((err) => {
  record("ui_smoke", false, `${err?.name || "Error"}: ${err?.message || String(err)}`);
  process.stdout.write(`${JSON.stringify({ ok: false, checks })}\n`);
  process.exitCode = 1;
});
