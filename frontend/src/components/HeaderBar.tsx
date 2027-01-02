/** 顶栏:品牌、缺 Key 提示、面板入口(服务/代码面板)、上下文条、开关组、思考强度。 */

import type { ReactNode } from "react";
import { ContextBar } from "./ContextBar";
import { EFFORT_HINTS, EFFORT_LABELS } from "../constants";
import type { CompactionInfo, ConfigView, ContextUsage, ReasoningEffort } from "../types";

type Props = {
  config: ConfigView | null;
  onOpenConfig: () => void;
  jobCounts: { total: number; running: number };
  jobsOpen: boolean;
  onToggleJobs: () => void;
  sessionId: string;
  context: ContextUsage | null;
  compacting: boolean;
  compaction: CompactionInfo | null;
  summary: string;
  showSummary: boolean;
  onToggleSummary: () => void;
  onCompact: () => void;
  compactDisabled: boolean;
  approvalRequired: boolean;
  onToggleApproval: () => void;
  approvalPending: boolean;
  approvalSaving?: boolean;
  evolution: boolean;
  onToggleEvolution: () => void;
  evolutionDisabled?: boolean;
  reasoningEffort: ReasoningEffort;
  onChangeReasoning: (effort: ReasoningEffort) => void;
  remoteRunning: boolean;
  /** 精简/详细模式:精简时折叠工具调用 */
  compactMode: boolean;
  onToggleCompact: () => void;
  /** CodeDock 代码面板开关 */
  codeOpen: boolean;
  onToggleCode: () => void;
  /** Token 与费用统计页面开关 */
  statsOpen: boolean;
  onToggleStats: () => void;
};

export function HeaderBar(props: Props) {
  const { config, jobCounts, approvalPending } = props;
  return (
    <header className="header">
      <div className="header-title">
        <span className="brand">
          <Logo size={24} />
          <span className="brand-name">nanocode</span>
        </span>
        {config && !config.api_key_set && (
          <button
            className="key-missing"
            onClick={props.onOpenConfig}
            title="在左侧「配置」面板填写 DeepSeek API Key,或设置环境变量 DEEPSEEK_API_KEY"
          >
            ⚠ 缺少 API Key
          </button>
        )}
      </div>
      <div className="header-right">
        <div className="header-segment" role="group" aria-label="面板入口">
          <button
            className={`segment-btn ${props.jobsOpen ? "active" : ""}`}
            onClick={props.onToggleJobs}
            aria-pressed={props.jobsOpen}
            title="后台服务:查看/停止/重启 Agent 启动的常驻进程"
          >
            <ServerIcon />
            <span>服务</span>
            {jobCounts.total > 0 && (
              <span className="segment-badge">
                {jobCounts.running > 0
                  ? `${jobCounts.running}/${jobCounts.total}`
                  : jobCounts.total}
              </span>
            )}
          </button>
          <button
            className={`segment-btn ${props.codeOpen ? "active" : ""}`}
            onClick={props.onToggleCode}
            aria-pressed={props.codeOpen}
            title="打开/关闭代码面板:查看、编辑并保存工作区文件"
          >
            <CodeIcon />
            <span>代码面板</span>
            <span className="segment-state">{props.codeOpen ? "开" : "关"}</span>
          </button>
          <button
            className={`segment-btn ${props.statsOpen ? "active" : ""}`}
            onClick={props.onToggleStats}
            aria-pressed={props.statsOpen}
            title="打开 Token 与费用统计页面"
          >
            <StatsIcon />
            <span>统计</span>
          </button>
        </div>

        {props.sessionId && (
          <ContextBar
            context={props.context}
            compacting={props.compacting}
            compaction={props.compaction}
            summary={props.summary}
            showSummary={props.showSummary}
            onToggleSummary={props.onToggleSummary}
            onCompact={props.onCompact}
            disabled={props.compactDisabled}
          />
        )}

        <div className="header-switches">
          <SwitchToggle
            label="人工审批"
            enabled={props.approvalRequired}
            onToggle={props.onToggleApproval}
            disabled={approvalPending || props.approvalSaving}
            title={
              approvalPending
                ? "请先批准或拒绝等待中的工具调用"
                : props.approvalSaving
                  ? "正在同步审批开关…"
                  : props.sessionId
                  ? props.approvalRequired
                    ? "已开启:执行 bash / write / edit / job_start 前需要批准"
                    : "已关闭:工具直接执行,不弹审批"
                  : "发送第一条消息时会带上当前开关状态"
            }
          />
          <SwitchToggle
            label="自进化"
            enabled={props.evolution}
            onToggle={props.onToggleEvolution}
            disabled={props.evolutionDisabled}
            title={
              props.evolution
                ? "自进化模式已开启:消息作为进化目标,自动修改并验证/提交或回滚"
                : "自进化模式已关闭:普通对话模式"
            }
          />
          <SwitchToggle
            label="详细模式"
            enabled={!props.compactMode}
            onToggle={props.onToggleCompact}
            title={
              props.compactMode
                ? "当前精简:工具调用折叠成组(点击开启详细模式)"
                : "当前详细:逐个显示工具过程(点击切换到精简模式)"
            }
          />
        </div>

        <EffortSelect
          value={props.reasoningEffort}
          onChange={props.onChangeReasoning}
          disabled={props.remoteRunning}
        />
      </div>
    </header>
  );
}

/**
 * 品牌标识:一个圆角方块里的三节点循环图(两条实线 + 一条虚线),
 * 对应项目本身的 LangGraph 结构 llm_call ⇄ tool_node。
 * 与 frontend/public/favicon.svg 是同一套图形,只是尺寸可调。
 */
function Logo({ size = 22 }: { size?: number }) {
  return (
    <svg
      className="brand-logo"
      width={size}
      height={size}
      viewBox="0 0 32 32"
      role="img"
      aria-label="nanocode"
    >
      <defs>
        <linearGradient
          id="nanocode-logo-gradient"
          x1="4"
          y1="2"
          x2="28"
          y2="30"
          gradientUnits="userSpaceOnUse"
        >
          <stop stopColor="#5b9bff" />
          <stop offset="0.55" stopColor="#2563eb" />
          <stop offset="1" stopColor="#16297a" />
        </linearGradient>
      </defs>
      <rect width="32" height="32" rx="9" fill="url(#nanocode-logo-gradient)" />
      <g fill="none" stroke="#ffffff" strokeWidth="2" strokeLinecap="round" opacity="0.72">
        <path d="M17.4 10.6 L10.6 20.2" />
        <path d="M11.9 21.4 L21.6 21.1" />
        <path d="M23.2 19.9 L19.4 12.4" strokeDasharray="2.4 2.6" />
      </g>
      <circle cx="17.6" cy="9.2" r="3.4" fill="#ffffff" />
      <circle cx="9.6" cy="22.2" r="2.7" fill="#ffffff" />
      <circle cx="23.6" cy="21.4" r="2.7" fill="#ffffff" />
    </svg>
  );
}

/** 内联 SVG 图标基座:统一尺寸、随文字颜色、禁止被 flex 压缩裁切 */
function Icon({ children, size = 14 }: { children: ReactNode; size?: number }) {
  return (
    <svg
      className="ui-icon"
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {children}
    </svg>
  );
}

function ServerIcon() {
  return (
    <Icon>
      <rect x="2" y="2.5" width="12" height="4" rx="1" />
      <rect x="2" y="9.5" width="12" height="4" rx="1" />
      <path d="M4.5 4.5h.01M4.5 11.5h.01" />
    </Icon>
  );
}

function StatsIcon() {
  return (
    <Icon>
      <path d="M2.5 13V8.5M6 13V4.5M9.5 13V7M13 13V2.5" />
    </Icon>
  );
}

function CodeIcon() {
  return (
    <Icon>
      <path d="M5.5 4.5 2.5 8l3 3.5" />
      <path d="m10.5 4.5 3 3.5-3 3.5" />
      <path d="m9 3-2 10" />
    </Icon>
  );
}

/** 统一开关:switch + label,文案明确显示当前状态(开/关) */
function SwitchToggle({
  label,
  enabled,
  onToggle,
  disabled,
  title,
}: {
  label: string;
  enabled: boolean;
  onToggle: () => void;
  disabled?: boolean;
  title?: string;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={enabled}
      aria-label={label}
      className={`switch-toggle ${enabled ? "on" : ""}`}
      onClick={onToggle}
      disabled={disabled}
      title={title}
    >
      <span className="switch-track">
        <span className="switch-knob" />
      </span>
      <span className="switch-label">{`${label}：${enabled ? "开" : "关"}`}</span>
    </button>
  );
}

/** 思考强度下拉(顶栏):与开关同高同圆角,但保留下拉箭头以区分控件类型 */
function EffortSelect(props: {
  value: ReasoningEffort;
  onChange: (effort: ReasoningEffort) => void;
  disabled: boolean;
}) {
  return (
    <label
      className="effort-select"
      title={`思考强度:${EFFORT_HINTS[props.value]}(下一轮生效)`}
    >
      <span>思考</span>
      <select
        value={props.value}
        onChange={(e) => props.onChange(e.target.value as ReasoningEffort)}
        disabled={props.disabled}
        aria-label="思考强度"
      >
        {(Object.keys(EFFORT_LABELS) as ReasoningEffort[]).map((key) => (
          <option key={key} value={key} title={EFFORT_HINTS[key]}>
            {EFFORT_LABELS[key]}
          </option>
        ))}
      </select>
    </label>
  );
}
