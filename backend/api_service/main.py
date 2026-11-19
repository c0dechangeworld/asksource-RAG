"""FastAPI 应用入口（api 服务：对话 + 后台 CRUD + 鉴权）。

这里**没有**启动期复位：在途作业已分属 chunk / vector 服务，各自在启动时复位自己那一段
（见 core/service_app.py）。api 手上不再有任何在途作业，替别人复位就是误伤。
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api_service.routes import api_router
from common.core.config import settings
from common.core.crypto import ensure_key_configured
from common.core.log_config import setup_logging


def create_app() -> FastAPI:
    setup_logging()
    # 本服务要把超管填的 embedding/LLM api_key 加密进 system_settings，
    # 密钥派生自 SECRET_KEY——占位串状态下"能存能读但换环境就解不开"，比起不来更难查
    ensure_key_configured()

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        debug=settings.debug,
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
