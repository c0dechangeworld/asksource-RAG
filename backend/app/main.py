"""FastAPI 应用入口。"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.services import api_router
from app.core.config import settings
from app.core.log_config import setup_logging

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动期复位上一代进程留下的在途文档：本进程刚起，不可能有自己的作业在跑，
    # 中间的 status 全是僵尸（既不会自己推进，又会令 prepare_ingest 恒 409）
    try:
        from app.core.database import AsyncSessionLocal
        from app.services.document_processor import reset_interrupted_ingests

        async with AsyncSessionLocal() as session:
            reset = await reset_interrupted_ingests(session)
        if reset:
            logger.warning("启动复位：%d 篇在途文档置为 failed", reset)
    except Exception:  # noqa: BLE001 - 复位只是清理，不该阻断服务启动
        logger.exception("启动复位在途文档失败（不影响服务启动）")
    yield


def create_app() -> FastAPI:
    setup_logging()

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        debug=settings.debug,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        # 不设 allow_credentials：认证走 Authorization: Bearer 头，不用 Cookie；
        # 且通配来源与 credentials 并存时浏览器会直接拒绝携带凭据的请求
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health", tags=["system"], summary="健康检查")
    async def health() -> dict[str, str]:
        return {"status": "ok", "app": settings.app_name}

    app.include_router(api_router, prefix=settings.api_prefix)
    return app


app = create_app()
