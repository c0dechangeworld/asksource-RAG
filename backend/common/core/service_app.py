"""内部服务（chunk / vector）的共用装配：日志、启动期复位、健康检查。

刻意与 api 服务的 create_app 分开：内部服务**不要** CORS（不经浏览器）、**不要** JWT 用户
上下文（调用方是服务不是人），也不该 import 到 api 的路由树——那会把整棵认证依赖拖进
只有两三台机器的内网进程里。

启动期复位在这里统一做，且强制要求传"自己那段"的在途状态集：拆服务后拿全集去复位就是
把对端正在跑的作业打成 failed，这个错必须由签名让调用方写不出来。
"""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI

from common.core.config import settings
from common.core.internal_auth import require_internal_token
from common.core.log_config import setup_logging
from common.models.kb_document import DocStatus

logger = logging.getLogger(__name__)


def create_service_app(
    *,
    title: str,
    router: APIRouter,
    in_flight: frozenset[DocStatus],
    interrupted_msg: str,
) -> FastAPI:
    """造一个内部服务：路由全部挂内部鉴权，启动期只复位自己那段的在途残留。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # 本进程刚起，不可能有自己的在途作业——凡是停在自己这段中间态的都是崩溃残留。
        # 复位失败绝不阻断启动：它只是清理尸体，清不掉也比服务不起来便宜。
        try:
            from common.core.database import AsyncSessionLocal
            from common.core.ingest_contract import reset_interrupted_ingests

            async with AsyncSessionLocal() as session:
                n = await reset_interrupted_ingests(session, in_flight, reason=interrupted_msg)
            if n:
                logger.warning("启动复位：%d 篇在途文档置为 failed（%s）", n, title)
        except Exception:  # noqa: BLE001
            logger.exception("启动复位在途文档失败（不影响服务启动）")
        yield

    setup_logging()
    app = FastAPI(
        title=title,
        version="0.1.0",
        debug=settings.debug,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
    )
    # 整棵路由树统一要内部凭据；未配置密钥时依赖内部自动放行（本地开发零配置）
    app.include_router(router, dependencies=[Depends(require_internal_token)])

    @app.get("/health", tags=["system"], summary="健康检查")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": title}

    return app
