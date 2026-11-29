"""本地 Web 仪表盘（FastAPI + Jinja2 + Bootstrap + ECharts）。

安全边界
--------
* 默认只监听 127.0.0.1，数据不出本机。
* 路由全部是只读展示 + 少量「写自选池 / 记成交」操作，**没有任何下单接口**。
"""

from __future__ import annotations

import threading
from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger

from app import __version__
from app.config import AppSettings
from app.web import api as web_api
from app.web import (
    api_account,
    api_actions,
    api_bt,
    api_closing,
    api_evidence,
    api_investment,
    api_lab,
    api_ops,
    api_pages,
    api_settings,
    routes,
)
from app.web.filters import register_filters

#: 新前端（React SPA）构建产物。`web/dist` 不存在时整个 /app 挂载跳过，
#: 后端起不来前端也不影响旧看板（双轨过渡）。
SPA_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"


#: 旧 Jinja2 看板（routes.router）已被新 SPA 全面接管。
#: 这里把旧看板的**页面路径**统一 308 重定向到 /app/，让旧面板不再作为
#: 独立页面可达；routes.router 里的 /api/* 与表单 POST 仍保留（健康检查
#: /api/health、内部接口、相关测试都依赖它们，不能删）。
#: 该路由必须注册在 routes.router 之前，才能抢先于旧页面的 GET 处理器。
_LEGACY_PAGE_PATHS = (
    "/",
    "/positions",
    "/market",
    "/signals",
    "/score",
    "/backtest",
    "/reports",
    "/settings",
    "/sim",
    "/sim/journal",
    "/sim/position",
    "/pick",
    "/plan",
)


def _legacy_redirect_to_spa() -> RedirectResponse:
    """旧看板页面 -> 新面板（308 永久重定向，浏览器书签/链接自动跟随）。"""
    return RedirectResponse(url="/app/", status_code=308)


legacy_router = APIRouter()
for _path in _LEGACY_PAGE_PATHS:
    legacy_router.add_api_route(_path, _legacy_redirect_to_spa, methods=["GET"])


def _mount_spa(app: FastAPI) -> None:
    """把 Vite 构建产物挂到 /app，并给客户端路由做 index.html 回退。"""
    if not SPA_DIST.is_dir():
        return

    assets_dir = SPA_DIST / "assets"
    if assets_dir.is_dir():
        app.mount("/app/assets", StaticFiles(directory=str(assets_dir)), name="spa-assets")

    root = SPA_DIST.resolve()

    @app.get("/app", include_in_schema=False)
    @app.get("/app/{path:path}", include_in_schema=False)
    def spa(path: str = "") -> FileResponse:
        # 只允许读 dist 内的真实文件，其余（含 ../ 穿越）一律回退 index.html
        if path:
            candidate = (root / path).resolve()
            if root in candidate.parents and candidate.is_file():
                return FileResponse(candidate)
        return FileResponse(root / "index.html")


def _start_web_scheduler(settings: AppSettings) -> object | None:
    """按配置拉起内置调度器（页面上的启停走 `scheduler_ctl`）。

    `scheduler_ctl` 负责记录运行状态与最近执行结果，页面才能看出
    「调度器已停止」而不是误以为数据在自动更新。
    """
    from app.web import scheduler_ctl

    return scheduler_ctl.autostart(settings)


def _lifespan(app: FastAPI):
    settings = app.state.settings
    scheduler = _start_web_scheduler(settings)
    closing = None
    if settings.closing_report.enabled:
        from apscheduler.schedulers.background import BackgroundScheduler

        from app.scheduler.jobs import add_closing_delivery

        closing = BackgroundScheduler(timezone="Asia/Shanghai", job_defaults={"coalesce": True, "max_instances": 1})
        add_closing_delivery(closing, settings)
        closing.start()
    app.state.closing_scheduler = closing
    app.state.scheduler = scheduler
    if scheduler is None:
        # 调度器关闭时仍要满足"开机补齐"：纸面台账只读数据库，补记是幂等的，
        # 与模拟仓是否常驻无关。
        def _paper_catch_up() -> None:
            try:
                from app.analysis import paper_tracking

                paper_tracking.catch_up(settings, replay_sim=False)
            except Exception as exc:  # noqa: BLE001 - 补记失败不能拖垮 Web
                logger.warning(f"启动时的纸面台账补齐失败：{exc}")

        threading.Thread(target=_paper_catch_up, name="web-paper-catchup", daemon=True).start()
    try:
        yield
    finally:
        if closing is not None:
            closing.shutdown(wait=False)
        if scheduler is not None:
            try:
                from app.web import scheduler_ctl

                scheduler_ctl.shutdown()
                logger.info("Web 内置调度器已停止")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"停止内置调度器时出错：{exc}")


def create_app(settings: AppSettings | None = None) -> FastAPI:
    """构建 FastAPI 应用（工厂函数，便于测试与 uvicorn 调用）。"""
    from app.config import load_settings

    settings = settings or load_settings()
    app = FastAPI(
        title=settings.web.title,
        version=__version__,
        description="个人自用、本地运行的 A股/基金投资研究与组合管理仪表盘",
        docs_url="/api/docs",
        redoc_url=None,
        lifespan=_lifespan,
    )
    from base64 import b64decode
    from binascii import Error as Base64Error
    from hmac import compare_digest
    from urllib.parse import urlsplit

    from fastapi.responses import PlainTextResponse

    @app.middleware("http")
    async def protect_workspace(request, call_next):
        token = request.app.state.settings.web.access_token
        if token:
            value = request.headers.get("authorization", "")
            try:
                method, encoded = value.split(" ", 1)
                raw = b64decode(encoded, validate=True)
                username, password = raw.split(b":", 1)
                authorized = method.lower() == "basic" and username == b"afc"
                authorized = authorized and compare_digest(password, token.get_secret_value().encode())
            except (ValueError, Base64Error):
                authorized = False
            if not authorized:
                return PlainTextResponse("Authentication required", status_code=401,
                                         headers={"WWW-Authenticate": 'Basic realm="AFC"'})
        origin = request.headers.get("origin")
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin:
            try:
                origin_url = urlsplit(origin)
                same_host = (origin_url.scheme == request.url.scheme
                             and origin_url.netloc == request.headers.get("host"))
            except ValueError:
                same_host = False
            if not same_host:
                return PlainTextResponse("Origin rejected", status_code=403)
        response = await call_next(request)
        if token:
            response.headers["Cache-Control"] = "private, no-store"
        return response

    app.state.settings = settings

    templates = routes.build_templates()
    register_filters(templates)
    app.state.templates = templates

    static_dir = routes.STATIC_DIR
    static_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # 旧看板页面：注册在 routes.router 之前，让这些路径 308 跳转到 /app/
    app.include_router(legacy_router)
    app.include_router(routes.router)
    # 新前端（SPA）用的 JSON API：与旧看板并行，路径统一 /api 前缀
    app.include_router(web_api.router)
    app.include_router(api_account.router)
    app.include_router(api_closing.router)
    app.include_router(api_investment.router)
    # 页面只读数据出口：行情/信号/温度/基金/回测/选股 + 模拟仓/报告/设置/证据层
    app.include_router(api_pages.router)
    app.include_router(api_settings.router)
    app.include_router(api_evidence.router)
    # 组合回测：运行列表/明细/曲线/成交/准入判定/后台运行
    app.include_router(api_bt.router)
    app.include_router(api_actions.router)
    # 模拟仓实验（R8）：实验列表/明细/运行/评估
    app.include_router(api_lab.router)
    # 运维中心：操作目录、长任务启停、数据状态、调度器开关
    app.include_router(api_ops.router)
    # 新前端页面：/app（构建产物存在才挂载）
    _mount_spa(app)
    return app


__all__ = ["create_app"]
