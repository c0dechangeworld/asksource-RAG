"""异步数据库引擎与会话管理（SQLAlchemy 2.0 async + aiomysql）。"""
from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from common.core.config import settings

# 会话时区：create_time/update_time 用 server_default=func.now()，即由 MySQL NOW() 按【会话时区】产出。
# 容器/宿主机系统时区多为 UTC，导致写入时间比北京时间早 8 小时。每个物理连接建立时统一
# 设为 +08:00（中国无夏令时，固定偏移即可），使裸 DATETIME 直接落北京时间。
_DB_TIME_ZONE = "+08:00"

engine = create_async_engine(
    settings.database_url,
    echo=settings.db_echo,
    pool_pre_ping=True,   # 断线自动重连
    pool_recycle=3600,    # MySQL wait_timeout 前回收连接
    # aiomysql 在每个新连接建立后执行 init_command，实现会话级时区固定
    connect_args={"init_command": f"SET time_zone = '{_DB_TIME_ZONE}'"},
)

AsyncSessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖：每个请求提供一个独立的异步会话。"""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
