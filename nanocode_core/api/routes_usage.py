"""Token 用量统计接口:按日/周/月/年聚合、累计概览与最近调用明细。"""

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from nanocode_core.agent import usage

router = APIRouter()


@router.get("/api/usage/stats")
def usage_stats(
    granularity: str = "day",
    date_from: str = Query("", alias="from"),
    date_to: str = Query("", alias="to"),
    session_id: str = Query(""),
):
    """按时间桶聚合(schema: bucket/prompt_tokens/completion_tokens/cache_hit_tokens/
    cache_miss_tokens/reasoning_tokens/total_tokens/cost/call_count)。"""
    try:
        result = usage.usage_stats(granularity, date_from, date_to, session_id)
    except ValueError as err:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(err)})
    return {"ok": True, **result}


@router.get("/api/usage/summary")
def usage_summary(session_id: str = Query("")):
    return {"ok": True, **usage.usage_summary(session_id)}


@router.get("/api/usage/recent")
def usage_recent(limit: int = 50, session_id: str = Query("")):
    return {"ok": True, "items": usage.usage_recent(limit, session_id)}
