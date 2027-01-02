"""模型定价与费用估算(元 / 百万 Token)。

价格表独立于查询与前端逻辑;支持通过环境变量适配:
- `NANOCODE_PRICING_JSON`: JSON 覆盖/追加模型价格,每项形如
  {"model": {"off_peak": {"cache_hit": .., "cache_miss": .., "output": ..},
             "peak": {"cache_hit": .., "cache_miss": .., "output": ..}}}
- `NANOCODE_PRICING_HOLIDAYS`: 逗号分隔的 YYYY-MM-DD 法定节假日(覆盖内置表)
高峰时段:北京时间周一至周五(不含法定节假日)09:00–12:00、14:00–18:00,其余为空闲。
"""

import json
import logging
import os
from datetime import date, datetime, timedelta, timezone

from nanocode_core import settings

log = logging.getLogger(__name__)

CURRENCY = "CNY"
PRICE_UNIT = "per_million_tokens"
DEFAULT_MODEL = "deepseek-flash"
BJ_TZ = timezone(timedelta(hours=8))  # 北京时间固定 UTC+8

# 单位:元 / 百万 Token;off_peak=空闲时段,peak=高峰时段
MODEL_PRICING: dict[str, dict[str, dict[str, float]]] = {
    "deepseek-flash": {
        "off_peak": {"cache_hit": 0.02, "cache_miss": 1.0, "output": 4.0},
        "peak": {"cache_hit": 0.04, "cache_miss": 2.0, "output": 8.0},
    },
    "deepseek-v4-pro": {
        "off_peak": {"cache_hit": 0.15, "cache_miss": 4.5, "output": 13.5},
        "peak": {"cache_hit": 0.30, "cache_miss": 9.0, "output": 27.0},
    },
}

# 内置中国法定节假日(2025–2027 常见安排;可通过 NANOCODE_PRICING_HOLIDAYS 覆盖/补充)
_DEFAULT_HOLIDAY_RANGES: tuple[tuple[str, str], ...] = (
    # 2025
    ("2025-01-01", "2025-01-01"),
    ("2025-01-28", "2025-02-04"),
    ("2025-04-04", "2025-04-06"),
    ("2025-05-01", "2025-05-05"),
    ("2025-05-31", "2025-06-02"),
    ("2025-10-01", "2025-10-08"),
    # 2026
    ("2026-01-01", "2026-01-03"),
    ("2026-02-15", "2026-02-23"),
    ("2026-04-04", "2026-04-06"),
    ("2026-05-01", "2026-05-05"),
    ("2026-06-19", "2026-06-21"),
    ("2026-09-25", "2026-09-27"),
    ("2026-10-01", "2026-10-07"),
    # 2027
    ("2027-01-01", "2027-01-03"),
    ("2027-02-05", "2027-02-11"),
    ("2027-04-03", "2027-04-05"),
    ("2027-05-01", "2027-05-05"),
    ("2027-06-09", "2027-06-11"),
    ("2027-09-15", "2027-09-17"),
    ("2027-10-01", "2027-10-07"),
)


def _expand_ranges(ranges: tuple[tuple[str, str], ...]) -> set[str]:
    days: set[str] = set()
    for start_text, end_text in ranges:
        try:
            start = date.fromisoformat(start_text)
            end = date.fromisoformat(end_text)
        except ValueError:
            continue
        if end < start:
            start, end = end, start
        current = start
        while current <= end:
            days.add(current.isoformat())
            current += timedelta(days=1)
    return days


_DEFAULT_HOLIDAYS: frozenset[str] = frozenset(_expand_ranges(_DEFAULT_HOLIDAY_RANGES))


def holidays() -> frozenset[str]:
    """当前生效的法定节假日集合(环境变量优先,格式 YYYY-MM-DD,逗号分隔)。"""
    raw = (os.environ.get("NANOCODE_PRICING_HOLIDAYS") or "").strip()
    if not raw:
        return _DEFAULT_HOLIDAYS
    parsed: set[str] = set()
    for piece in raw.split(","):
        text = piece.strip()
        if not text:
            continue
        try:
            parsed.add(date.fromisoformat(text).isoformat())
        except ValueError:
            log.warning("ignore invalid holiday date in NANOCODE_PRICING_HOLIDAYS: %s", text)
    return frozenset(parsed) if parsed else _DEFAULT_HOLIDAYS


def pricing_table() -> dict[str, dict[str, dict[str, float]]]:
    """返回当前价格表(内置 + NANOCODE_PRICING_JSON 覆盖);解析失败仅 warning。"""
    table = {
        model: {period: dict(rates) for period, rates in periods.items()}
        for model, periods in MODEL_PRICING.items()
    }
    raw = (os.environ.get("NANOCODE_PRICING_JSON") or "").strip()
    if not raw:
        return table
    try:
        override = json.loads(raw)
    except ValueError as err:
        log.warning("ignore invalid NANOCODE_PRICING_JSON: %s", err)
        return table
    if not isinstance(override, dict):
        log.warning("ignore NANOCODE_PRICING_JSON: expected object")
        return table
    for model, periods in override.items():
        if not isinstance(model, str) or not isinstance(periods, dict):
            continue
        target = table.setdefault(model, {"off_peak": {}, "peak": {}})
        for period in ("off_peak", "peak"):
            rates = periods.get(period)
            if not isinstance(rates, dict):
                continue
            merged = target.setdefault(period, {})
            for key in ("cache_hit", "cache_miss", "output"):
                if key in rates:
                    try:
                        merged[key] = float(rates[key])
                    except (TypeError, ValueError):
                        continue
    return table


def resolve_model(model: str | None = None) -> tuple[str, bool]:
    """解析生效模型;返回 (价格表模型名, 是否发生未知模型回退)。"""
    table = pricing_table()
    requested = str(model or "").strip()
    if requested in table:
        return requested, False
    default = str(getattr(settings, "MODEL", "") or "").strip()
    if default in table:
        if requested:
            return default, True
        return default, False
    return DEFAULT_MODEL, bool(requested)


def parse_timestamp(value: datetime | str | None = None) -> datetime:
    """把 datetime / ISO 字符串解析为北京时间 aware datetime;非法值回落到当前时间。"""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            dt = datetime.now(BJ_TZ)
    else:
        dt = datetime.now(BJ_TZ)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=BJ_TZ)
    return dt.astimezone(BJ_TZ)


def is_peak(value: datetime | str | None = None) -> bool:
    """是否高峰时段:北京时间周一至周五(非节假日) 09:00–12:00 / 14:00–18:00。"""
    dt = parse_timestamp(value)
    if dt.weekday() >= 5:
        return False
    if dt.date().isoformat() in holidays():
        return False
    minutes = dt.hour * 60 + dt.minute
    return (9 * 60 <= minutes < 12 * 60) or (14 * 60 <= minutes < 18 * 60)


def rates_for(model: str | None, period: str) -> dict[str, float]:
    table = pricing_table()
    resolved, fell_back = resolve_model(model)
    if fell_back:
        log.warning(
            "unknown model %r for pricing; fallback to %s", model, resolved
        )
    period_key = "peak" if period == "peak" else "off_peak"
    rates = table[resolved][period_key]
    return {
        "cache_hit": float(rates.get("cache_hit", 0.0)),
        "cache_miss": float(rates.get("cache_miss", 0.0)),
        "output": float(rates.get("output", 0.0)),
    }


def calculate_cost(
    model: str | None,
    at: datetime | str | None,
    prompt_tokens: int,
    completion_tokens: int,
    cache_hit_tokens: int = 0,
    cache_miss_tokens: int | None = None,
) -> float:
    """按模型、调用时间(高峰/空闲)与三类 Token 计算本次费用(元)。"""
    prompt = max(0, int(prompt_tokens or 0))
    completion = max(0, int(completion_tokens or 0))
    hit = max(0, int(cache_hit_tokens or 0))
    if cache_miss_tokens is None:
        miss = max(prompt - hit, 0)
    else:
        miss = max(0, int(cache_miss_tokens or 0))
    period = "peak" if is_peak(at) else "off_peak"
    rates = rates_for(model, period)
    cost = (
        hit * rates["cache_hit"]
        + miss * rates["cache_miss"]
        + completion * rates["output"]
    ) / 1_000_000
    return float(cost)


def current_pricing(model: str | None = None, at: datetime | str | None = None) -> dict:
    """给统计 API/前端展示的当前模型单价快照。"""
    resolved, fell_back = resolve_model(model)
    if fell_back:
        log.warning(
            "unknown model %r for pricing; fallback to %s", model, resolved
        )
    table = pricing_table()[resolved]
    period = "peak" if is_peak(at) else "off_peak"
    normalized = {
        period_key: {
            key: float(table[period_key].get(key, 0.0))
            for key in ("cache_hit", "cache_miss", "output")
        }
        for period_key in ("peak", "off_peak")
    }
    return {
        "model": resolved,
        "requested_model": str(model or ""),
        "fallback": fell_back,
        "currency": CURRENCY,
        "unit": PRICE_UNIT,
        "period": period,
        "rates": normalized,
    }
