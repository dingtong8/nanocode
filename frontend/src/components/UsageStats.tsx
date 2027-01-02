/** Token 与费用统计页面(懒加载):概览卡片 + 纯 SVG 趋势图 + 最近调用明细。 */

import { useEffect, useMemo, useState } from "react";
import {
  fetchUsageRecent,
  fetchUsageStats,
  fetchUsageSummary,
} from "../api";
import type {
  UsageBucket,
  UsageCallType,
  UsageGranularity,
  UsageRecentItem,
  UsageSummary,
} from "../api";

const GRANULARITIES: { key: UsageGranularity; label: string }[] = [
  { key: "day", label: "日" },
  { key: "week", label: "周" },
  { key: "month", label: "月" },
  { key: "year", label: "年" },
];

const GRANULARITY_RANGES: Record<UsageGranularity, string> = {
  day: "最近 30 天（按日）",
  week: "最近 12 周（按周）",
  month: "最近 12 个月（按月）",
  year: "全部（按年）",
};

const COST_DISCLAIMER =
  "费用为按公开价目表估算，仅供参考，最终以 DeepSeek 控制台实际账单为准。";

const CALL_TYPE_LABELS: Record<UsageCallType, string> = {
  chat: "主对话",
  title: "标题生成",
  input_completion: "输入补全",
  compact: "压缩摘要",
  subagent: "子代理",
  review: "Review",
  verify: "Verify",
  other: "其他",
};

function callTypeLabel(type?: string): string {
  const key = (type || "other") as UsageCallType;
  return CALL_TYPE_LABELS[key] || "其他";
}

function shortSession(sessionId: string): string {
  return sessionId ? sessionId.slice(0, 8) : "—";
}

function EmptyUsage() {
  return (
    <div className="stats-empty">
      <div>暂无用量记录</div>
      <div className="stats-empty-hint">
        发起对话或使用输入补全后，这里会自动记录 Token 消耗。
      </div>
    </div>
  );
}

function usageStatusLabel(status?: string): string {
  if (status === "incomplete") return "（用量不完整）";
  if (status === "unknown") return "（usage 未知）";
  return "";
}

export const MAX_CHART_POINTS = 60;

function formatTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(n >= 100_000 ? 0 : 1)}K`;
  return String(n);
}

function formatCost(cost: number): string {
  if (!cost) return "¥0.0000";
  if (cost < 0.01) return `¥${cost.toFixed(6)}`;
  return `¥${cost.toFixed(4)}`;
}

function formatTime(iso: string): string {
  if (!iso) return "-";
  return iso.replace("T", " ").replace(/\+08:00$/, "");
}

/** 大量数据点时按相邻桶合并降采样,保证图表不超过 maxPoints 个点。 */
export function downsampleBuckets(
  buckets: UsageBucket[],
  maxPoints = MAX_CHART_POINTS,
): UsageBucket[] {
  if (buckets.length <= maxPoints) return buckets;
  const chunk = Math.ceil(buckets.length / maxPoints);
  const result: UsageBucket[] = [];
  for (let i = 0; i < buckets.length; i += chunk) {
    const group = buckets.slice(i, i + chunk);
    const sum = (key: keyof UsageBucket) =>
      group.reduce((total, item) => total + Number(item[key] || 0), 0);
    result.push({
      bucket: group[group.length - 1].bucket,
      prompt_tokens: sum("prompt_tokens"),
      completion_tokens: sum("completion_tokens"),
      cache_hit_tokens: sum("cache_hit_tokens"),
      cache_miss_tokens: sum("cache_miss_tokens"),
      reasoning_tokens: sum("reasoning_tokens"),
      total_tokens: sum("total_tokens"),
      cost: sum("cost"),
      call_count: sum("call_count"),
    });
  }
  return result;
}

type ChartProps = { buckets: UsageBucket[] };

/** 纯 SVG 柱状图(Token)+ 折线图(费用),原生 <title> 作为悬浮提示。 */
function UsageTrendChart({ buckets }: ChartProps) {
  const width = 760;
  const height = 280;
  const pad = { left: 58, right: 58, top: 22, bottom: 38 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;
  const maxTokens = Math.max(1, ...buckets.map((item) => item.total_tokens));
  const maxCost = Math.max(1e-9, ...buckets.map((item) => item.cost));
  const step = plotW / Math.max(1, buckets.length);
  const barW = Math.max(2, Math.min(22, step * 0.55));
  const baseY = pad.top + plotH;
  const xAt = (index: number) => pad.left + step * (index + 0.5);
  const tokenY = (value: number) => baseY - (value / maxTokens) * plotH;
  const costY = (value: number) => baseY - (value / maxCost) * plotH;
  const costPoints = buckets
    .map((item, index) => `${xAt(index).toFixed(1)},${costY(item.cost).toFixed(1)}`)
    .join(" ");
  const labelEvery = Math.max(1, Math.ceil(buckets.length / 6));
  const tokenTicks = [0, 0.5, 1].map((ratio) => ({
    ratio,
    label: formatTokens(Math.round(maxTokens * ratio)),
  }));

  return (
    <svg
      className="stats-chart"
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label="Token 消耗与费用趋势图"
    >
      {tokenTicks.map((tick) => {
        const y = baseY - tick.ratio * plotH;
        return (
          <g key={tick.ratio}>
            <line
              x1={pad.left}
              y1={y}
              x2={width - pad.right}
              y2={y}
              stroke="var(--border)"
              strokeDasharray="3 3"
            />
            <text x={pad.left - 8} y={y + 4} textAnchor="end" className="stats-axis-text">
              {tick.label}
            </text>
          </g>
        );
      })}
      <text
        x={width - pad.right + 8}
        y={pad.top + 4}
        className="stats-axis-text stats-cost-label"
      >
        {formatCost(maxCost)}
      </text>
      {buckets.map((item, index) => {
        const x = xAt(index) - barW / 2;
        const y = tokenY(item.total_tokens);
        const barH = Math.max(0, baseY - y);
        return (
          <rect
            key={`bar-${item.bucket}-${index}`}
            x={x}
            y={y}
            width={barW}
            height={barH}
            rx={2}
            className="stats-bar"
          >
            <title>
              {`${item.bucket}\nToken: ${item.total_tokens}（输入 ${item.prompt_tokens} / 输出 ${item.completion_tokens}${item.reasoning_tokens ? `，含思考 ${item.reasoning_tokens}` : ""}）\n缓存命中: ${item.cache_hit_tokens} / 未命中: ${item.cache_miss_tokens}\n费用: ${formatCost(item.cost)}\n调用: ${item.call_count} 次`}
            </title>
          </rect>
        );
      })}
      {buckets.length > 1 && (
        <polyline points={costPoints} className="stats-cost-line" />
      )}
      {buckets.map((item, index) => (
        <circle
          key={`dot-${item.bucket}-${index}`}
          cx={xAt(index)}
          cy={costY(item.cost)}
          r={2.6}
          className="stats-cost-dot"
        >
          <title>{`${item.bucket} · 费用 ${formatCost(item.cost)}`}</title>
        </circle>
      ))}
      <line
        x1={pad.left}
        y1={baseY}
        x2={width - pad.right}
        y2={baseY}
        stroke="var(--border)"
      />
      {buckets.map((item, index) =>
        index % labelEvery === 0 || index === buckets.length - 1 ? (
          <text
            key={`label-${item.bucket}-${index}`}
            x={xAt(index)}
            y={height - 14}
            textAnchor="middle"
            className="stats-axis-text"
          >
            {item.bucket.length > 10 ? item.bucket.slice(-7) : item.bucket}
          </text>
        ) : null,
      )}
    </svg>
  );
}

type Props = { sessionId?: string; onClose: () => void };

export default function UsageStats({ sessionId = "", onClose }: Props) {
  const [granularity, setGranularity] = useState<UsageGranularity>("day");
  const [sessionScope, setSessionScope] = useState<"current" | "all">(
    sessionId ? "current" : "all",
  );
  const [buckets, setBuckets] = useState<UsageBucket[]>([]);
  const [summary, setSummary] = useState<UsageSummary | null>(null);
  const [recent, setRecent] = useState<UsageRecentItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const activeSessionId = sessionScope === "current" && sessionId ? sessionId : "";

  useEffect(() => {
    if (!sessionId) setSessionScope("all");
  }, [sessionId]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  useEffect(() => {
    let cancelled = false;
    setError("");
    void Promise.all([fetchUsageSummary(activeSessionId), fetchUsageRecent(50, activeSessionId)])
      .then(([nextSummary, nextRecent]) => {
        if (cancelled) return;
        setSummary(nextSummary);
        setRecent(nextRecent);
      })
      .catch((err: Error) => {
        if (!cancelled) setError(err.message || "加载用量概览失败");
      });
    return () => {
      cancelled = true;
    };
  }, [activeSessionId]);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError("");
    fetchUsageStats(granularity, "", "", activeSessionId)
      .then((result) => {
        if (cancelled) return;
        setBuckets(result.buckets);
      })
      .catch((err: Error) => {
        if (cancelled) return;
        setBuckets([]);
        setError(err.message || "加载用量趋势失败");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [granularity, activeSessionId]);

  const chartBuckets = useMemo(() => downsampleBuckets(buckets), [buckets]);
  const cacheRate = summary ? summary.cache_hit_rate * 100 : 0;
  const pricing = summary?.pricing;
  const offPeak = pricing?.rates.off_peak;
  const peak = pricing?.rates.peak;
  const incompleteCalls = summary?.incomplete_calls ?? 0;
  const unknownCalls = summary?.unknown_calls ?? 0;
  const reasoningTokens = summary?.reasoning_tokens ?? 0;
  const mainCalls = summary?.main_calls ?? 0;
  const auxCalls = summary?.aux_calls ?? 0;
  const callTypeCounts = summary?.call_type_counts ?? {};
  const scopeText = activeSessionId
    ? `当前会话（${shortSession(activeSessionId)}）`
    : "全部会话";
  const callTypeBreakdown = Object.entries(CALL_TYPE_LABELS)
    .map(([key, label]) => `${label} ${callTypeCounts[key] ?? 0}`)
    .join(" · ");

  return (
    <div className="stats-page-overlay" role="dialog" aria-modal="true" aria-label="用量统计">
      <div className="stats-page">
        <div className="stats-head">
          <div>
            <div className="stats-title">Token 与费用统计</div>
            <div className="stats-subtitle">
              {pricing && offPeak && peak
                ? `当前默认模型 ${pricing.model}（历史费用按每条记录的模型与调用时段分别计算）· 空闲：命中 ${offPeak.cache_hit} · 未命中 ${offPeak.cache_miss} · 输出 ${offPeak.output} 元/百万 · 高峰：命中 ${peak.cache_hit} · 未命中 ${peak.cache_miss} · 输出 ${peak.output} 元/百万`
                : "按日 / 周 / 月 / 年聚合 Token 消耗与估算费用"}
            </div>
            <div className="stats-range" aria-live="polite">
              统计区间：{GRANULARITY_RANGES[granularity]} · 会话范围：{scopeText}
            </div>
          </div>
          <div className="stats-head-actions">
            <div className="header-segment" role="group" aria-label="统计时间粒度">
              {GRANULARITIES.map((item) => (
                <button
                  key={item.key}
                  className={`segment-btn ${granularity === item.key ? "active" : ""}`}
                  aria-pressed={granularity === item.key}
                  onClick={() => setGranularity(item.key)}
                  title={GRANULARITY_RANGES[item.key]}
                >
                  {item.label}
                </button>
              ))}
            </div>
            <div className="header-segment" role="group" aria-label="会话筛选">
              <button
                className={`segment-btn ${sessionScope === "current" ? "active" : ""}`}
                aria-pressed={sessionScope === "current"}
                disabled={!sessionId}
                onClick={() => setSessionScope("current")}
                title={sessionId ? `只看当前会话 ${shortSession(sessionId)}` : "当前没有打开的会话"}
              >
                当前会话
              </button>
              <button
                className={`segment-btn ${sessionScope === "all" ? "active" : ""}`}
                aria-pressed={sessionScope === "all"}
                onClick={() => setSessionScope("all")}
                title="统计全部会话（含辅助调用）"
              >
                全部会话
              </button>
            </div>
            <button className="stats-close" onClick={onClose} title="关闭统计页面 (Esc)">
              ×
            </button>
          </div>
        </div>

        <div className="stats-disclaimer" role="note">
          {COST_DISCLAIMER}
        </div>
        {incompleteCalls + unknownCalls > 0 && (
          <div className="stats-warning" role="status">
            其中 {incompleteCalls + unknownCalls} 次调用未收到完整 usage（中止/断流或响应未返回
            usage），仅记录已获取到的部分，总用量与费用可能偏低。
          </div>
        )}

        {error && <div className="stats-error">{error}</div>}

        <div className="stats-cards">
          <div className="stats-card">
            <span className="stats-card-label">总 Token</span>
            <strong>{formatTokens(summary?.total_tokens ?? 0)}</strong>
            <em>
              输入 {formatTokens(summary?.prompt_tokens ?? 0)} · 输出{" "}
              {formatTokens(summary?.completion_tokens ?? 0)}
              {reasoningTokens > 0 ? `（含思考 ${formatTokens(reasoningTokens)}）` : ""}
            </em>
          </div>
          <div className="stats-card">
            <span className="stats-card-label">总费用（估算）</span>
            <strong>{formatCost(summary?.total_cost ?? summary?.cost ?? 0)}</strong>
            <em>按每条记录模型与高峰/空闲时段本地估算</em>
          </div>
          <div className="stats-card">
            <span className="stats-card-label">缓存命中率</span>
            <strong>{cacheRate.toFixed(1)}%</strong>
            <em>
              命中 {formatTokens(summary?.cache_hit_tokens ?? 0)} · 未命中{" "}
              {formatTokens(summary?.cache_miss_tokens ?? 0)}
            </em>
          </div>
          <div className="stats-card" title={callTypeBreakdown}>
            <span className="stats-card-label">调用次数</span>
            <strong>主对话 {mainCalls} 次</strong>
            <em>
              辅助调用 {auxCalls} 次（输入补全 {callTypeCounts.input_completion ?? 0} · 压缩{" "}
              {callTypeCounts.compact ?? 0} · 子代理 {callTypeCounts.subagent ?? 0}）· 合计{" "}
              {summary?.call_count ?? 0} 次
            </em>
          </div>
        </div>

        <section className="stats-section">
          <div className="stats-section-head">
            <span>Token 消耗柱状图 / 费用折线图</span>
            <span className="stats-legend">
              <i className="legend-bar" /> Token
              <i className="legend-line" /> 费用
            </span>
          </div>
          {loading ? (
            <div className="stats-empty">加载中…</div>
          ) : buckets.length === 0 ? (
            <EmptyUsage />
          ) : (
            <UsageTrendChart buckets={chartBuckets} />
          )}
        </section>

        <section className="stats-section">
          <div className="stats-section-head">
            <span>最近调用明细</span>
            <span className="stats-muted">最多展示最近 50 次</span>
          </div>
          <div className="stats-table-wrap">
            <table className="stats-table">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>会话</th>
                  <th>调用类型</th>
                  <th>模型</th>
                  <th>输入</th>
                  <th>输出</th>
                  <th>缓存命中</th>
                  <th>费用</th>
                </tr>
              </thead>
              {recent.length === 0 ? (
                <tbody>
                  <tr>
                    <td colSpan={8}>
                      <EmptyUsage />
                    </td>
                  </tr>
                </tbody>
              ) : (
                <tbody>
                  {recent.map((item) => (
                    <tr key={item.id}>
                      <td
                        title={`${item.created_at}${
                          item.status && item.status !== "complete"
                            ? ` · usage=${item.status}`
                            : ""
                        }`}
                      >
                        {formatTime(item.created_at)}
                        {usageStatusLabel(item.status)}
                      </td>
                      <td title={item.session_id || "未关联会话"}>
                        {shortSession(item.session_id)}
                      </td>
                      <td title={item.call_type || "other"}>
                        {callTypeLabel(item.call_type)}
                      </td>
                      <td>{item.model}</td>
                      <td>{item.prompt_tokens.toLocaleString()}</td>
                      <td
                        title={
                          (item.reasoning_tokens ?? 0) > 0
                            ? `输出含思考 ${item.reasoning_tokens} tokens`
                            : undefined
                        }
                      >
                        {item.completion_tokens.toLocaleString()}
                        {(item.reasoning_tokens ?? 0) > 0
                          ? `（含思考 ${item.reasoning_tokens}）`
                          : ""}
                      </td>
                      <td>{item.cache_hit_tokens.toLocaleString()}</td>
                      <td>{formatCost(item.cost)}</td>
                    </tr>
                  ))}
                </tbody>
              )}
            </table>
          </div>
        </section>
      </div>
    </div>
  );
}
