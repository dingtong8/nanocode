"""FastAPI 应用装配:中间件、路由、以及前端静态文件托管。

前端产物位于仓库的 frontend/dist(由 `cd frontend && npm run build` 生成);
找不到时仍然能起服务(只有 API),根路径会返回一条「请先构建前端」的提示。
"""

import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from nanocode_core.api import (
    routes_chat,
    routes_code,
    routes_config,
    routes_jobs,
    routes_sessions,
    routes_usage,
)
from nanocode_core.common.runtime import is_loopback_address

# nanocode_core/api/app.py → nanocode_core/api → nanocode_core → 项目根目录
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FRONTEND_DIST = os.path.join(REPO_ROOT, "frontend", "dist")

MISSING_FRONTEND_HTML = (
    "<h1>nanocode</h1>"
    "<p>没有找到前端构建产物,目前只有接口在跑。</p>"
    "<p>源码运行时请先构建前端:<code>cd frontend &amp;&amp; npm install "
    "&amp;&amp; npm run build</code>,或开发模式用 <code>npm run dev</code>"
    "(会把 /api 代理到 127.0.0.1:8001)。</p>"
    "<p>接口文档:<a href='/docs'>/docs</a></p>"
)


def find_dist() -> str:
    """找到前端构建产物所在目录;没有构建时返回空串。"""
    if os.path.exists(os.path.join(FRONTEND_DIST, "index.html")):
        return FRONTEND_DIST
    return ""


def mount_frontend(app: FastAPI, dist_dir: str) -> None:
    """把前端产物挂到根路径(/ 与 /assets、/favicon.svg)。"""
    assets_dir = os.path.join(dist_dir, "assets")
    if os.path.isdir(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/")
    def index():
        return FileResponse(os.path.join(dist_dir, "index.html"))

    # 站点图标由 vite 从 frontend/public 复制到 dist 根目录;只挂了 /assets,
    # 这里单独把它暴露出来,否则生产模式下 /favicon.svg 会 404
    @app.get("/favicon.svg")
    def favicon():
        path = os.path.join(dist_dir, "favicon.svg")
        if not os.path.exists(path):
            return JSONResponse(status_code=404, content={"error": "favicon not found"})
        return FileResponse(path, media_type="image/svg+xml")


app = FastAPI(title="nanocode Web")


@app.middleware("http")
async def local_only(request, call_next):
    """默认仅本机受信使用:/api/chat、/api/jobs、/api/code/file 等可执行/改文件接口
    当前没有身份认证,拒绝非回环来源,避免 --host 0.0.0.0 时被局域网直接调用。"""
    client_host = request.client.host if request.client else ""
    if not is_loopback_address(client_host):
        return JSONResponse(
            status_code=403,
            content={
                "error": (
                    "服务当前仅允许本机访问；如需对外监听，请先实现身份认证、"
                    "请求来源防护与危险操作授权"
                )
            },
        )
    return await call_next(request)


# vite dev server (5173) 等本地前端跨域调试用;生产走同域/代理
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)

for module in (
    routes_config,
    routes_sessions,
    routes_chat,
    routes_jobs,
    routes_code,
    routes_usage,
):
    app.include_router(module.router)

DIST_DIR = find_dist()

if DIST_DIR:
    mount_frontend(app, DIST_DIR)
else:

    @app.get("/")
    def index_missing():
        return HTMLResponse(MISSING_FRONTEND_HTML, status_code=200)
