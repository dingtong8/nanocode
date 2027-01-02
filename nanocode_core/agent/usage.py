"""上下文占用计量 + Token 用量持久化与统计查询。

- context_usage: 当前会话上下文占用(界面展示/自动压缩判断);
- record_usage / record_response_usage: 每次 LLM 调用写入 SQLite token_usage;
- stream_with_usage / invoke_with_usage: 所有 LLM 调用入口(主 Agent、摘要、子代理、
  输入补全、Review 等)统一经过的用量记录包装;流式异常/中止标记 incomplete,
  响应完全缺少 usage 字段标记 unknown,绝不用本地字符数估算 Token;
- usage_stats / usage_summary / usage_recent: 统计 API 数据源(SQLite strftime 聚合)。
"""

import json
import logging
from datetime import date, datetime, timedelta

from langchain.messages import AIMessage, AnyMessage

from nanocode_core import pricing, settings
from nanocode_core.agent.llm import build_summary_prompt, build_system_prompt
from nanocode_core.agent.tools import tools
from nanocode_core.common.runtime import current_session_id
from nanocode_core.common.text import estimate_message_tokens, estimate_text_tokens
from nanocode_core.settings import (
    AUTO_COMPACT_RATIO,
    CONTEXT_WINDOW,
    MAX_INPUT_TOKENS,
    SOFT_COMPACT_RATIO,
)
from nanocode_core.storage import db as storage_db

log = logging.getLogger(__name__)

_TOOL_SCHEMA_TOKENS: int | None = None
_GRANULARITY_FORMATS = {
    "day": "%Y-%m-%d",
    "week": "%Y-%W",
    "month": "%Y-%m",
    "year": "%Y",
}

# token_usage.status 取值:正常收到 usage / 中止断流只拿到部分 / 响应完全缺 usage
USAGE_COMPLETE = "complete"
USAGE_INCOMPLETE = "incomplete"
USAGE_UNKNOWN = "unknown"
USAGE_STATUSES = (USAGE_COMPLETE, USAGE_INCOMPLETE, USAGE_UNKNOWN)

# token_usage.call_type 取值:每次模型调用的来源分类
USAGE_CALL_TYPES = (
    "chat",
    "title",
    "input_completion",
    "compact",
    "subagent",
    "review",
    "verify",
    "other",
)
# 主对话相关调用(其余归为辅助调用:输入补全/标题/压缩/子代理/其他)
MAIN_CALL_TYPES = ("chat", "review", "verify")


def tool_schema_tokens() -> int:
    """工具 schema 固定占用的 token(每次请求都会带上,算进上下文占用)"""
    global _TOOL_SCHEMA_TOKENS
    if _TOOL_SCHEMA_TOKENS is None:
        from langchain_core.utils.function_calling import convert_to_openai_tool

        schemas = [convert_to_openai_tool(t) for t in tools]
        _TOOL_SCHEMA_TOKENS = estimate_text_tokens(json.dumps(schemas, ensure_ascii=False))
    return _TOOL_SCHEMA_TOKENS


def _int_value(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _pick_int(mapping: dict, keys: tuple[str, ...]) -> tuple[int, bool]:
    """按顺序取第一个存在且非 None 的字段;返回 (值, 字段是否存在)。"""
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return _int_value(mapping[key]), True
    return 0, False


def extract_usage(
    usage_metadata: dict | None = None, response_metadata: dict | None = None
) -> dict:
    """从 LangChain usage_metadata / 供应商原始 usage 中提取 token 与缓存命中信息。

    DeepSeek 字段:prompt_tokens / completion_tokens / prompt_cache_hit_tokens /
    prompt_cache_miss_tokens,且 prompt_tokens = hit + miss。
    完全缺失缓存字段时按 0 记录;仅缺 miss 时按 prompt - hit 推导以保持守恒。
    """
    meta = usage_metadata if isinstance(usage_metadata, dict) else {}
    raw_details = meta.get("input_token_details")
    details = raw_details if isinstance(raw_details, dict) else {}
    input_tokens = _int_value(meta.get("input_tokens"))
    output_tokens = _int_value(meta.get("output_tokens"))
    cache_read, saw_hit = _pick_int(details, ("cache_read", "cache_read_input_tokens"))
    if not saw_hit:
        cache_read, saw_hit = _pick_int(
            meta, ("cache_read_input_tokens", "cache_read", "prompt_cache_hit_tokens")
        )
    cache_creation, saw_creation = _pick_int(
        details, ("cache_creation", "cache_creation_input_tokens")
    )
    if not saw_creation:
        cache_creation, saw_creation = _pick_int(
            meta, ("cache_creation_input_tokens", "prompt_cache_creation_tokens")
        )
    cache_miss, saw_miss = _pick_int(details, ("cache_miss", "cache_miss_input_tokens"))
    if not saw_miss:
        cache_miss, saw_miss = _pick_int(
            meta, ("cache_miss_input_tokens", "prompt_cache_miss_tokens")
        )
    resp = response_metadata if isinstance(response_metadata, dict) else {}
    raw_usage = resp.get("token_usage") or resp.get("usage") or {}
    if isinstance(raw_usage, dict):
        if not input_tokens:
            input_tokens = _int_value(
                raw_usage.get("input_tokens") or raw_usage.get("prompt_tokens")
            )
        if not output_tokens:
            output_tokens = _int_value(
                raw_usage.get("output_tokens") or raw_usage.get("completion_tokens")
            )
        if not saw_hit:
            cache_read, saw_hit = _pick_int(
                raw_usage, ("prompt_cache_hit_tokens", "cache_read_input_tokens")
            )
        if not saw_creation:
            cache_creation, saw_creation = _pick_int(
                raw_usage, ("cache_creation_input_tokens",)
            )
        if not saw_miss:
            cache_miss, saw_miss = _pick_int(
                raw_usage, ("prompt_cache_miss_tokens", "cache_miss_input_tokens")
            )
    if saw_hit and not saw_miss:
        # 只提供命中字段时按 prompt_tokens = hit + miss 守恒推导
        cache_miss = max(input_tokens - cache_read, 0)

    # 思考 Token(reasoning):DeepSeek/OpenAI 兼容流式通常把 reasoning_tokens 放在
    # completion_tokens_details 里且已包含在 completion_tokens 中;部分供应商会把
    # reasoning_tokens 作为独立字段返回(未计入 completion_tokens)。两种形状都处理,
    # 独立的必须合并进输出 Token,确保费用不漏算 reasoning。
    output_details = meta.get("output_token_details")
    output_details = output_details if isinstance(output_details, dict) else {}
    reasoning_tokens, saw_meta_reasoning = _pick_int(
        output_details, ("reasoning", "reasoning_tokens")
    )
    meta_reasoning_nested = saw_meta_reasoning
    reasoning_from_meta_top = False
    if not saw_meta_reasoning:
        reasoning_tokens, saw_meta_reasoning = _pick_int(
            meta, ("reasoning_tokens", "reasoning_output_tokens")
        )
        reasoning_from_meta_top = saw_meta_reasoning
    reasoning_nested = False
    reasoning_top_level = False
    raw_nested_reasoning = 0
    raw_top_reasoning = 0
    if isinstance(raw_usage, dict):
        raw_completion_details = raw_usage.get("completion_tokens_details")
        if not isinstance(raw_completion_details, dict):
            raw_completion_details = {}
        raw_output_details = raw_usage.get("output_tokens_details")
        if not isinstance(raw_output_details, dict):
            raw_output_details = {}
        raw_nested_reasoning, saw_raw_nested = _pick_int(
            raw_completion_details, ("reasoning_tokens",)
        )
        if not saw_raw_nested:
            raw_nested_reasoning, saw_raw_nested = _pick_int(
                raw_output_details, ("reasoning_tokens",)
            )
        raw_top_reasoning, saw_raw_top = _pick_int(
            raw_usage, ("reasoning_tokens", "reasoning_output_tokens")
        )
        reasoning_nested = saw_raw_nested
        reasoning_top_level = saw_raw_top
        if not saw_meta_reasoning and saw_raw_nested:
            reasoning_tokens, saw_meta_reasoning = raw_nested_reasoning, True
        if not saw_meta_reasoning and saw_raw_top:
            reasoning_tokens, saw_meta_reasoning = raw_top_reasoning, True
    # usage_metadata.output_token_details.reasoning 与 DeepSeek 的
    # completion_tokens_details.reasoning_tokens 都是嵌套口径(已包含在 completion_tokens);
    # 只有顶层独立字段(或 completion_tokens 小于 reasoning_tokens,明显未包含)才叠加,
    # 避免重复计费,同时不遗漏独立返回的思考 Token。
    if reasoning_tokens > 0:
        separate = False
        if reasoning_top_level and not reasoning_nested:
            separate = True
        elif output_tokens < reasoning_tokens:
            separate = True
        elif (
            reasoning_from_meta_top
            and not meta_reasoning_nested
            and not reasoning_nested
        ):
            separate = True
        if separate:
            output_tokens += reasoning_tokens

    cache_hit_rate = round(cache_read / input_tokens * 100, 1) if input_tokens else 0.0
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "cache_read": cache_read,
        "cache_creation": cache_creation,
        "cache_hit_tokens": cache_read,
        "cache_miss_tokens": cache_miss,
        "cache_hit_rate": cache_hit_rate,
    }


def context_usage(
    messages: list[AnyMessage], summary: str = "", compaction: dict | None = None
) -> dict:
    """当前上下文的 token 占用,用于展示与自动压缩判断。

    最近一次模型调用返回的 usage 是最准的锚点:input_tokens 就是当时的完整提示词
    (system + 工具 schema + 摘要 + 历史),加上它自己的输出就是调用后的上下文,
    再补上之后新增消息(工具结果等)的估算即可。拿不到锚点(如刚压缩完)时退回纯估算。
    """
    compaction = compaction or {}
    # 压缩只看 messages_after 之后的消息,更早的锚点已经不对应当前的上下文了
    min_anchor = int(compaction.get("messages_after") or 0)
    anchor: AIMessage | None = None
    anchor_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        if i < min_anchor:
            break
        msg = messages[i]
        if isinstance(msg, AIMessage) and msg.usage_metadata:
            anchor, anchor_idx = msg, i
            break

    if anchor is not None:
        parsed = extract_usage(anchor.usage_metadata, getattr(anchor, "response_metadata", None))
        input_tokens = parsed["input_tokens"]
        output_tokens = parsed["output_tokens"]
        cache_read = parsed["cache_read"]
        cache_creation = parsed["cache_creation"]
        cache_miss = parsed["cache_miss_tokens"]
        cache_hit_rate = parsed["cache_hit_rate"]
        tokens = input_tokens + output_tokens
        for msg in messages[anchor_idx + 1 :]:
            tokens += estimate_message_tokens(msg)
        exact = True
    else:
        tokens = estimate_text_tokens(build_system_prompt()) + tool_schema_tokens()
        if summary:
            tokens += estimate_text_tokens(build_summary_prompt(summary))
        tokens += sum(estimate_message_tokens(msg) for msg in messages)
        input_tokens = tokens
        output_tokens = 0
        cache_read = 0
        cache_creation = 0
        cache_miss = 0
        cache_hit_rate = 0.0
        exact = False

    return {
        "tokens": tokens,
        "window": CONTEXT_WINDOW,
        "percent": round(tokens / CONTEXT_WINDOW * 100, 1),
        "auto_compact_percent": round(AUTO_COMPACT_RATIO * 100, 1),
        "soft_compact_percent": round(SOFT_COMPACT_RATIO * 100, 1),
        "max_input_tokens": MAX_INPUT_TOKENS,
        "messages": len(messages),
        "has_summary": bool(summary),
        "exact": exact,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read": cache_read,
        "cache_creation": cache_creation,
        "cache_hit_tokens": cache_read,
        "cache_miss_tokens": cache_miss,
        "cache_hit_rate": cache_hit_rate,
    }


# ---------------------------------------------------------------- 用量持久化
def _normalize_status(status: str | None) -> str:
    value = str(status or "").strip().lower()
    return value if value in USAGE_STATUSES else USAGE_UNKNOWN


def _normalize_call_type(call_type: str | None) -> str:
    value = str(call_type or "").strip().lower()
    return value if value in USAGE_CALL_TYPES else "other"


def _response_has_usage(response) -> bool:
    """响应是否真的带了 API usage 字段(不看正文内容,不做本地估算)。"""
    if response is None:
        return False
    meta = getattr(response, "usage_metadata", None)
    if isinstance(meta, dict) and meta:
        return True
    resp = getattr(response, "response_metadata", None)
    if isinstance(resp, dict):
        raw = resp.get("token_usage") or resp.get("usage")
        if isinstance(raw, dict) and raw:
            return True
    return False


def record_usage(
    *,
    session_id: str = "",
    model: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cache_hit_tokens: int = 0,
    cache_miss_tokens: int | None = None,
    reasoning_tokens: int = 0,
    call_type: str = "other",
    created_at: datetime | str | None = None,
    status: str = USAGE_COMPLETE,
) -> int | None:
    """写入一条 token_usage 记录(含按模型/时段估算的 cost);失败只 warning 不抛异常。

    completion_tokens 为计费口径的输出 Token(已合并独立的思考 Token);
    reasoning_tokens 为 API usage 报告的思考 Token 明细。
    status: complete=正常收到 API usage;incomplete=中止/断流只记录已获取部分;
    unknown=响应未包含 usage 字段(数值为 0,但明确标记为未知而非静默 0)。
    call_type: chat/title/input_completion/compact/subagent/review/verify/other。
    """
    try:
        prompt = max(0, int(prompt_tokens or 0))
        completion = max(0, int(completion_tokens or 0))
        hit = max(0, int(cache_hit_tokens or 0))
        reasoning = max(0, int(reasoning_tokens or 0))
        if cache_miss_tokens is None:
            miss = max(prompt - hit, 0)
        else:
            miss = max(0, int(cache_miss_tokens or 0))
        timestamp = pricing.parse_timestamp(created_at)
        created_text = timestamp.isoformat(timespec="seconds")
        model_name = str(model or "").strip() or str(
            getattr(settings, "MODEL", "") or pricing.DEFAULT_MODEL
        )
        resolved_status = _normalize_status(status)
        resolved_call_type = _normalize_call_type(call_type)
        cost = pricing.calculate_cost(
            model_name, timestamp, prompt, completion, hit, miss
        )
        if resolved_status != USAGE_COMPLETE:
            log.warning(
                "token usage %s (type=%s model=%s prompt=%d completion=%d reasoning=%d "
                "cache_hit=%d cache_miss=%d)",
                resolved_status,
                resolved_call_type,
                model_name,
                prompt,
                completion,
                reasoning,
                hit,
                miss,
            )
        with storage_db._lock, storage_db._conn:
            cursor = storage_db._conn.execute(
                "INSERT INTO token_usage "
                "(session_id, created_at, model, prompt_tokens, completion_tokens, "
                " cache_hit_tokens, cache_miss_tokens, reasoning_tokens, cost, status, call_type) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(session_id or ""),
                    created_text,
                    model_name,
                    prompt,
                    completion,
                    hit,
                    miss,
                    reasoning,
                    float(cost),
                    resolved_status,
                    resolved_call_type,
                ),
            )
            return int(cursor.lastrowid) if cursor.lastrowid is not None else None
    except Exception as err:
        log.warning("record token usage failed: %s", err)
        return None


def record_response_usage(
    response,
    *,
    session_id: str = "",
    model: str | None = None,
    created_at: datetime | str | None = None,
    status: str | None = None,
    call_type: str = "other",
) -> int | None:
    """从模型响应(usage_metadata / response_metadata)提取并持久化一次调用。

    只消费 API 返回的 usage 字段;若响应完全没有 usage 且未显式指定 status,
    记为 unknown(数值为 0),不根据文本长度估算 Token。
    """
    usage_metadata = getattr(response, "usage_metadata", None) if response is not None else None
    response_metadata = (
        getattr(response, "response_metadata", None) if response is not None else None
    )
    parsed = extract_usage(usage_metadata, response_metadata)
    if status is None:
        status = USAGE_COMPLETE if _response_has_usage(response) else USAGE_UNKNOWN
    return record_usage(
        session_id=session_id,
        model=model or getattr(settings, "MODEL", "") or pricing.DEFAULT_MODEL,
        prompt_tokens=parsed["input_tokens"],
        completion_tokens=parsed["output_tokens"],
        cache_hit_tokens=parsed["cache_hit_tokens"],
        cache_miss_tokens=parsed["cache_miss_tokens"],
        reasoning_tokens=parsed.get("reasoning_tokens", 0),
        call_type=call_type,
        created_at=created_at,
        status=status,
    )


def _safe_record_response(
    response,
    *,
    session_id: str,
    model_name: str,
    status: str | None,
    call_type: str,
) -> int | None:
    try:
        return record_response_usage(
            response,
            session_id=session_id,
            model=model_name,
            status=status,
            call_type=call_type,
        )
    except Exception as err:  # 记录失败不影响模型调用/Agent loop
        log.warning("record response usage failed: %s", err)
        return None


def invoke_with_usage(
    model,
    messages: list,
    *,
    session_id: str | None = None,
    model_name: str | None = None,
    call_type: str = "other",
):
    """统一非流式 LLM 调用包装:调用模型 -> 按 API usage 记录 -> 返回响应。

    所有非流式调用入口(输入补全、子代理等)都应走这里;异常/无 usage 也会
    记录为 unknown 或 incomplete,再原样抛出异常交给调用方处理。
    """
    sid = current_session_id() if session_id is None else session_id
    label = model_name or getattr(settings, "MODEL", "") or pricing.DEFAULT_MODEL
    ctype = _normalize_call_type(call_type)
    try:
        response = model.invoke(messages)
    except Exception as err:
        log.warning("llm %s invoke failed before usage: %s", ctype, err)
        _safe_record_response(
            None,
            session_id=sid,
            model_name=label,
            status=USAGE_INCOMPLETE,
            call_type=ctype,
        )
        raise
    _safe_record_response(
        response,
        session_id=sid,
        model_name=label,
        status=None,
        call_type=ctype,
    )
    return response


def stream_with_usage(
    model,
    prompt: list,
    *,
    session_id: str | None = None,
    model_name: str | None = None,
    call_type: str = "other",
    on_chunk=None,
    before_finalize=None,
):
    """统一流式 LLM 调用包装:消费流、累积响应并在结束时按 API usage 落库。

    - 正常结束且收到 usage -> status=complete;正常结束但无 usage -> unknown;
    - 用户中止/断流/异常中途退出 -> status=incomplete,记录已获取到的部分
      usage 字段(若有),随后原样抛出异常;
    - 只读取 chunk 的 usage_metadata / response_metadata,绝不用正文字符估算。
    返回累积后的完整响应(无任何 chunk 时返回 None)。
    """
    sid = current_session_id() if session_id is None else session_id
    label = model_name or getattr(settings, "MODEL", "") or pricing.DEFAULT_MODEL
    ctype = _normalize_call_type(call_type)
    full = None
    last_usage_chunk = None
    stream = None
    try:
        stream = model.stream(prompt)
        try:
            for chunk in stream:
                full = chunk if full is None else full + chunk
                if _response_has_usage(chunk):
                    last_usage_chunk = chunk
                if on_chunk is not None:
                    on_chunk(chunk)
        finally:
            close = getattr(stream, "close", None)
            if close:
                try:
                    close()
                except Exception:
                    pass
        if before_finalize is not None:
            before_finalize()
    except BaseException as err:
        partial = last_usage_chunk if last_usage_chunk is not None else full
        log.warning("llm %s stream aborted before final usage: %s", ctype, err)
        _safe_record_response(
            partial,
            session_id=sid,
            model_name=label,
            status=USAGE_INCOMPLETE,
            call_type=ctype,
        )
        raise
    _safe_record_response(
        full,
        session_id=sid,
        model_name=label,
        status=None,
        call_type=ctype,
    )
    return full


# ---------------------------------------------------------------- 统计查询
def _normalize_granularity(granularity: str | None) -> str:
    value = str(granularity or "day").strip().lower()
    if value not in _GRANULARITY_FORMATS:
        raise ValueError("granularity 必须是 day|week|month|year")
    return value


def _normalize_date_bound(value: str | datetime | None) -> str:
    """把 from/to 统一成 YYYY-MM-DD;空值或非法值返回空串(不报错,忽略该边界)。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return pricing.parse_timestamp(value).date().isoformat()
    text = str(value).strip()
    if not text:
        return ""
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return ""
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(pricing.BJ_TZ)
    return parsed.date().isoformat()


def _row_getter(row, columns: tuple[str, ...]):
    """兼容 sqlite3.Row 与普通元组行的取值器(按列名映射)。"""
    if hasattr(row, "keys"):
        return lambda key: row[key]
    positions = {name: index for index, name in enumerate(columns)}
    return lambda key: row[positions[key]]


def _default_from_date(granularity: str, today: date) -> str:
    if granularity == "day":
        return (today - timedelta(days=29)).isoformat()
    if granularity == "week":
        monday = today - timedelta(days=today.weekday() + 7 * 11)
        return monday.isoformat()
    if granularity == "month":
        month_index = today.year * 12 + (today.month - 1) - 11
        year, month_zero = divmod(month_index, 12)
        return date(year, month_zero + 1, 1).isoformat()
    return ""


def usage_stats(
    granularity: str = "day",
    date_from: str | datetime | None = None,
    date_to: str | datetime | None = None,
    session_id: str = "",
) -> dict:
    """按日/周/月/年分桶聚合(SQLite strftime 完成分组,不把明细拉到 Python)。

    session_id 非空时只统计该会话;空串 = 全部会话。
    """
    gran = _normalize_granularity(granularity)
    fmt = _GRANULARITY_FORMATS[gran]
    today = pricing.parse_timestamp(None).date()
    from_text = _normalize_date_bound(date_from) or _default_from_date(gran, today)
    to_text = _normalize_date_bound(date_to)
    sid = str(session_id or "").strip()[:100]
    where: list[str] = []
    params: list = [fmt]
    if sid:
        where.append("session_id = ?")
        params.append(sid)
    if from_text:
        where.append("strftime('%Y-%m-%d', created_at) >= ?")
        params.append(from_text)
    if to_text:
        where.append("strftime('%Y-%m-%d', created_at) <= ?")
        params.append(to_text)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    sql = (
        "SELECT strftime(?, created_at) AS bucket, "
        "SUM(prompt_tokens) AS prompt_tokens, "
        "SUM(completion_tokens) AS completion_tokens, "
        "SUM(cache_hit_tokens) AS cache_hit_tokens, "
        "SUM(cache_miss_tokens) AS cache_miss_tokens, "
        "SUM(reasoning_tokens) AS reasoning_tokens, "
        "SUM(cost) AS cost, COUNT(*) AS call_count "
        f"FROM token_usage{where_sql} "
        "GROUP BY bucket ORDER BY bucket ASC"
    )
    try:
        with storage_db._lock:
            rows = storage_db._conn.execute(sql, tuple(params)).fetchall()
    except Exception as err:
        log.warning("query token usage stats failed: %s", err)
        rows = []
    buckets: list[dict] = []
    for row in rows:
        bucket = row["bucket"] if hasattr(row, "keys") else row[0]
        if not bucket:
            continue
        get = _row_getter(
            row,
            (
                "bucket",
                "prompt_tokens",
                "completion_tokens",
                "cache_hit_tokens",
                "cache_miss_tokens",
                "reasoning_tokens",
                "cost",
                "call_count",
            ),
        )
        prompt = int(get("prompt_tokens") or 0)
        completion = int(get("completion_tokens") or 0)
        buckets.append(
            {
                "bucket": str(bucket),
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "cache_hit_tokens": int(get("cache_hit_tokens") or 0),
                "cache_miss_tokens": int(get("cache_miss_tokens") or 0),
                "reasoning_tokens": int(get("reasoning_tokens") or 0),
                "total_tokens": prompt + completion,
                "cost": round(float(get("cost") or 0.0), 8),
                "call_count": int(get("call_count") or 0),
            }
        )
    return {
        "granularity": gran,
        "from": from_text,
        "to": to_text,
        "session_id": sid,
        "buckets": buckets,
    }


def usage_summary(session_id: str = "") -> dict:
    """累计总量、缓存命中率、当前模型单价、估算总费用与调用来源分类。"""
    sid = str(session_id or "").strip()[:100]
    where_sql = " WHERE session_id = ?" if sid else ""
    params: tuple = (sid,) if sid else ()
    totals = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cache_hit_tokens": 0,
        "cache_miss_tokens": 0,
        "reasoning_tokens": 0,
        "total_cost": 0.0,
        "call_count": 0,
        "incomplete_calls": 0,
        "unknown_calls": 0,
    }
    call_type_counts = {call_type: 0 for call_type in USAGE_CALL_TYPES}
    try:
        with storage_db._lock:
            row = storage_db._conn.execute(
                "SELECT SUM(prompt_tokens) AS prompt_tokens, "
                "SUM(completion_tokens) AS completion_tokens, "
                "SUM(cache_hit_tokens) AS cache_hit_tokens, "
                "SUM(cache_miss_tokens) AS cache_miss_tokens, "
                "SUM(reasoning_tokens) AS reasoning_tokens, "
                "SUM(cost) AS total_cost, COUNT(*) AS call_count, "
                "SUM(CASE WHEN status = 'incomplete' THEN 1 ELSE 0 END) AS incomplete_calls, "
                "SUM(CASE WHEN status = 'unknown' THEN 1 ELSE 0 END) AS unknown_calls "
                f"FROM token_usage{where_sql}",
                params,
            ).fetchone()
            count_rows = storage_db._conn.execute(
                "SELECT call_type, COUNT(*) AS n FROM token_usage"
                f"{where_sql} GROUP BY call_type",
                params,
            ).fetchall()
        if row is not None:
            get = _row_getter(
                row,
                (
                    "prompt_tokens",
                    "completion_tokens",
                    "cache_hit_tokens",
                    "cache_miss_tokens",
                    "reasoning_tokens",
                    "total_cost",
                    "call_count",
                    "incomplete_calls",
                    "unknown_calls",
                ),
            )
            totals = {
                "prompt_tokens": int(get("prompt_tokens") or 0),
                "completion_tokens": int(get("completion_tokens") or 0),
                "cache_hit_tokens": int(get("cache_hit_tokens") or 0),
                "cache_miss_tokens": int(get("cache_miss_tokens") or 0),
                "reasoning_tokens": int(get("reasoning_tokens") or 0),
                "total_cost": float(get("total_cost") or 0.0),
                "call_count": int(get("call_count") or 0),
                "incomplete_calls": int(get("incomplete_calls") or 0),
                "unknown_calls": int(get("unknown_calls") or 0),
            }
        for crow in count_rows:
            ctype = str((crow["call_type"] if hasattr(crow, "keys") else crow[0]) or "other")
            n = int((crow["n"] if hasattr(crow, "keys") else crow[1]) or 0)
            key = ctype if ctype in call_type_counts else "other"
            call_type_counts[key] += n
    except Exception as err:
        log.warning("query token usage summary failed: %s", err)
    hit = totals["cache_hit_tokens"]
    miss = totals["cache_miss_tokens"]
    denominator = hit + miss
    main_calls = sum(call_type_counts.get(name, 0) for name in MAIN_CALL_TYPES)
    aux_calls = max(0, totals["call_count"] - main_calls)
    totals.update(
        {
            "total_tokens": totals["prompt_tokens"] + totals["completion_tokens"],
            "cache_hit_rate": round(hit / denominator, 4) if denominator else 0.0,
            "cost": round(totals["total_cost"], 8),
            "total_cost": round(totals["total_cost"], 8),
            "main_calls": main_calls,
            "aux_calls": aux_calls,
            "call_type_counts": call_type_counts,
            "session_id": sid,
            "model": str(getattr(settings, "MODEL", "") or pricing.DEFAULT_MODEL),
            "pricing": pricing.current_pricing(),
        }
    )
    return totals


def usage_recent(limit: int = 50, session_id: str = "") -> list[dict]:
    """最近的 LLM 调用明细(按时间/id 倒序);session_id 非空时只看该会话。"""
    try:
        count = max(1, min(200, int(limit)))
    except (TypeError, ValueError):
        count = 50
    sid = str(session_id or "").strip()[:100]
    where_sql = " WHERE session_id = ?" if sid else ""
    params: list = [sid] if sid else []
    params.append(count)
    try:
        with storage_db._lock:
            rows = storage_db._conn.execute(
                "SELECT id, session_id, created_at, model, prompt_tokens, "
                "completion_tokens, cache_hit_tokens, cache_miss_tokens, cost, status, "
                "reasoning_tokens, call_type "
                f"FROM token_usage{where_sql} ORDER BY created_at DESC, id DESC LIMIT ?",
                tuple(params),
            ).fetchall()
    except Exception as err:
        log.warning("query recent token usage failed: %s", err)
        rows = []
    items: list[dict] = []
    for row in rows:
        get = _row_getter(
            row,
            (
                "id",
                "session_id",
                "created_at",
                "model",
                "prompt_tokens",
                "completion_tokens",
                "cache_hit_tokens",
                "cache_miss_tokens",
                "cost",
                "status",
                "reasoning_tokens",
                "call_type",
            ),
        )
        prompt = int(get("prompt_tokens") or 0)
        completion = int(get("completion_tokens") or 0)
        items.append(
            {
                "id": int(get("id") or 0),
                "session_id": str(get("session_id") or ""),
                "created_at": str(get("created_at") or ""),
                "model": str(get("model") or ""),
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "cache_hit_tokens": int(get("cache_hit_tokens") or 0),
                "cache_miss_tokens": int(get("cache_miss_tokens") or 0),
                "reasoning_tokens": int(get("reasoning_tokens") or 0),
                "total_tokens": prompt + completion,
                "cost": round(float(get("cost") or 0.0), 8),
                "status": str(get("status") or USAGE_COMPLETE),
                "call_type": str(get("call_type") or "other"),
            }
        )
    return items
