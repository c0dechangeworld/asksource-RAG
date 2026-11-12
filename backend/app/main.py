"""FastAPI 应用入口。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.services import api_router
from app.core.config import settings
from app.core.log_config import setup_logging


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 预留：启动时初始化连接池/向量库等，关闭时清理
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
