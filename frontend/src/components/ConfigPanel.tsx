/** 左侧边栏底部的「配置」入口 + 弹出层(popover):输入补全开关、DeepSeek API Key、已发现技能。 */

import { useEffect, useRef, useState } from "react";
import { clearApiKey, detectEnvKey, fetchSkills, saveApiKey } from "../api";
import type { SkillInfo } from "../api";
import type { ConfigView } from "../types";

type Props = {
  config: ConfigView | null;
  /** 面板展开状态(由外层控制:顶栏的「缺少 API Key」按钮也能把它打开) */
  open: boolean;
  onToggle: () => void;
  onClose: () => void;
  /** 配置变化后通知外层(顶栏的「缺少 API Key」提示据此更新) */
  onChange: (config: ConfigView) => void;
  /** 输入框 AI 补全开关(关闭后不再发起任何补全请求) */
  completionEnabled: boolean;
  onToggleCompletion: () => void;
  /** 当前工作区(用于列出该工作区与项目级技能) */
  workspace: string;
};

/** 左侧边栏底部:一行入口 + 固定定位的弹出层(不撑开侧栏布局) */
export function ConfigPanel({
  config,
  open,
  onToggle,
  onClose,
  onChange,
  completionEnabled,
  onToggleCompletion,
  workspace,
}: Props) {
  const actions = useConfigActions(onChange);
  const [showKey, setShowKey] = useState(false);
  const [skills, setSkills] = useState<SkillInfo[]>([]);
  const inputRef = useRef<HTMLInputElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) {
      actions.setNotice(null); // 收起时清掉上一次的提示,下次展开是干净的
      return;
    }
    inputRef.current?.focus();
    let alive = true;
    fetchSkills(workspace).then((list) => {
      if (alive) setSkills(list);
    });
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, workspace]);

  // 点击外部或按 Esc 关闭弹出层
  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: MouseEvent) => {
      const target = event.target as Node;
      if (panelRef.current?.contains(target) || buttonRef.current?.contains(target)) return;
      onClose();
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open, onClose]);

  const source = config?.api_key_source ?? "none";
  const set = Boolean(config?.api_key_set);
  const stateText = !set ? "未配置" : source === "env" ? "环境变量" : "已配置";

  return (
    <div className="config-block">
      <button
        ref={buttonRef}
        className={`config-toggle ${open ? "open" : ""} ${set ? "" : "missing"}`}
        onClick={onToggle}
        aria-expanded={open}
        title={
          config?.config_path
            ? `DeepSeek API Key · 保存在 ${config.config_path}`
            : "DeepSeek API Key"
        }
      >
        <GearIcon />
        <span className="config-toggle-label">配置</span>
        <span className={`config-dot ${source}`} />
        <span className={`config-state ${source}`}>{stateText}</span>
        <span className="config-toggle-arrow">{open ? "▾" : "▸"}</span>
      </button>

      {open && (
        <div
          className="config-popover"
          ref={panelRef}
          role="dialog"
          aria-modal="false"
          aria-label="配置"
        >
          <div className="config-popover-head">
            <span className="config-popover-title">配置</span>
            <button className="config-popover-close" onClick={onClose} title="关闭 (Esc)">
              ×
            </button>
          </div>

          <div className="config-section">
            <div className="config-section-title">输入框 AI 补全</div>
            <div className="config-switch-row">
              <span className="config-switch-text">
                输入停顿后以灰字显示补全建议（Tab 或右键接受，Esc 取消）
              </span>
              <button
                type="button"
                role="switch"
                aria-checked={completionEnabled}
                aria-label="输入框 AI 补全"
                className={`switch-toggle ${completionEnabled ? "on" : ""}`}
                onClick={onToggleCompletion}
              >
                <span className="switch-track">
                  <span className="switch-knob" />
                </span>
                <span className="switch-label">{completionEnabled ? "开" : "关"}</span>
              </button>
            </div>
          </div>

          <div className="config-section">
            <div className="config-section-title">DeepSeek API Key</div>
            <div className="config-key-input">
              <input
                ref={inputRef}
                type={showKey ? "text" : "password"}
                value={actions.keyInput}
                placeholder="粘贴 DeepSeek API Key"
                onChange={(e) => actions.setKeyInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.nativeEvent.isComposing) {
                    e.preventDefault();
                    void actions.save();
                  }
                }}
                disabled={actions.busy}
                spellCheck={false}
                autoComplete="off"
              />
              <button
                className="config-eye"
                onClick={() => setShowKey((v) => !v)}
                title={showKey ? "隐藏" : "显示"}
                aria-label={showKey ? "隐藏 API Key" : "显示 API Key"}
                tabIndex={-1}
              >
                {showKey ? "隐藏" : "显示"}
              </button>
            </div>
            <div className="config-actions">
              <button
                className="config-btn primary"
                onClick={() => void actions.save()}
                disabled={actions.busy || !actions.keyInput.trim()}
              >
                {actions.busy ? "保存中…" : "保存"}
              </button>
              <button
                className="config-btn secondary"
                onClick={() => void actions.detect()}
                disabled={actions.busy}
                title="检测环境变量 DEEPSEEK_API_KEY"
              >
                检测环境变量
              </button>
              {config?.saved_key_set && (
                <button
                  className="config-link danger"
                  onClick={() => void actions.clear()}
                  disabled={actions.busy}
                  title="清除本地保存的 Key（环境变量里的不受影响）"
                >
                  清除
                </button>
              )}
            </div>
            {actions.notice && (
              <div className={`config-message ${actions.notice.kind}`}>{actions.notice.text}</div>
            )}
          </div>

          <div className="config-section">
            <div className="config-section-title">已发现技能</div>
            {skills.length === 0 ? (
              <div className="config-hint">
                暂无技能（可在项目 data/skills/ 或工作区 .nanocode/skills/ 添加）
              </div>
            ) : (
              <ul className="config-skills">
                {skills.map((skill) => (
                  <li key={skill.name} className="config-skill">
                    <div className="config-skill-name">{skill.name}</div>
                    <div className="config-skill-desc">{skill.description}</div>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

/** 侧栏入口的齿轮图标(内联 SVG,避免 emoji 字体差异导致裁切/错位) */
function GearIcon() {
  return (
    <svg
      className="config-toggle-icon"
      width="14"
      height="14"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.4"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <circle cx="8" cy="8" r="2.2" />
      <path d="M8 1.8v1.6M8 12.6v1.6M1.8 8h1.6M12.6 8h1.6M3.6 3.6l1.1 1.1M11.3 11.3l1.1 1.1M12.4 3.6l-1.1 1.1M4.7 11.3l-1.1 1.1" />
    </svg>
  );
}

type Notice = { kind: "ok" | "warn" | "err"; text: string };

/** 配置面板的动作:保存 / 清除 / 检测环境变量里的 DeepSeek API Key */
function useConfigActions(onChange: (config: ConfigView) => void) {
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [keyInput, setKeyInput] = useState("");

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    setNotice(null);
    try {
      await fn();
    } catch (err) {
      setNotice({ kind: "err", text: (err as Error).message });
    } finally {
      setBusy(false);
    }
  };

  /** 保存输入的 key(后端先校验,无效会被拒绝) */
  const save = () =>
    run(async () => {
      const text = keyInput.trim();
      if (!text) return;
      const res = await saveApiKey(text);
      if (!res.ok) {
        setNotice({ kind: "err", text: res.error || "保存失败" });
        return;
      }
      if (res.config) onChange(res.config);
      setKeyInput("");
      setNotice(
        res.warning ? { kind: "warn", text: res.warning } : { kind: "ok", text: "已保存" },
      );
    });

  /** 检测环境变量 DEEPSEEK_API_KEY 是否已设置 */
  const detect = () =>
    run(async () => {
      const res = await detectEnvKey();
      if (res.config) onChange(res.config);
      setNotice(
        res.detected
          ? { kind: "ok", text: `环境变量 ${res.env_key_name} 可用（${res.hint}）` }
          : { kind: "warn", text: `未检测到环境变量 ${res.env_key_name}` },
      );
    });

  /** 清除本地保存的 key(环境变量里的仍然生效) */
  const clear = () =>
    run(async () => {
      const res = await clearApiKey();
      if (res.config) onChange(res.config);
      setNotice({ kind: "ok", text: "已清除" });
    });

  return { busy, notice, setNotice, keyInput, setKeyInput, save, detect, clear };
}
