"""FastAPI 依赖注入：数据库会话、当前用户解析。"""
from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from common.core.database import get_db
from api_service.security import TokenDecodeError, decode_token
from common.models.user import User
from common.repositories.user_repo import UserRepository

# 从 Authorization: Bearer <token> 中提取
bearer_scheme = HTTPBearer(auto_error=False)

DBSession = Annotated[AsyncSession, Depends(get_db)]


def get_user_repo(session: DBSession) -> UserRepository:
    return UserRepository(session)


async def get_current_user(
    session: DBSession,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)] = None,
) -> User:
    """校验 access token 并返回当前登录用户，失败抛 401。"""
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="未认证或凭证无效",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None:
        raise unauthorized

    try:
        payload = decode_token(credentials.credentials, expected_type="access")
    except TokenDecodeError:
        raise unauthorized from None

    try:
        user_id = int(payload.get("sub"))
    except (TypeError, ValueError):
        raise unauthorized from None

    user = await UserRepository(session).get_by_id(user_id)
    if user is None or not user.is_active:
        raise unauthorized
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def require_superuser(user: CurrentUser) -> User:
    """超管门禁：在 get_current_user 之上追加 is_superuser 校验，失败抛 403。

    平台级写操作（系统设置/密钥管理）统一挂本依赖；is_superuser 无自助升级接口，
    仅数据库字段控制，故这里不再叠加二级角色表。
    """
    if not user.is_superuser:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅超级管理员可执行此操作",
        )
    return user


SuperUser = Annotated[User, Depends(require_superuser)]
