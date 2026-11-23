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


async def _resolve_user(
    session: AsyncSession,
    credentials: HTTPAuthorizationCredentials | None,
) -> User | None:
    """凭据 → 用户，任一环节不成立即 None。这里是“谁算登录着”的唯一口径，
    强制与可选两条路径共用：两处各写一份解码规则，早晚会写成两套，而口径不一致
    意味着同一个 token 在某个接口是登录、在另一个接口是游客。"""
    if credentials is None:
        return None
    try:
        payload = decode_token(credentials.credentials, expected_type="access")
        user_id = int(payload.get("sub"))
    except (TokenDecodeError, TypeError, ValueError):
        return None
    user = await UserRepository(session).get_by_id(user_id)
    if user is None or not user.is_active:
        return None
    return user


async def get_current_user(
    session: DBSession,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)] = None,
) -> User:
    """校验 access token 并返回当前登录用户，失败抛 401。"""
    user = await _resolve_user(session, credentials)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未认证或凭证无效",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def get_optional_user(
    session: DBSession,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)] = None,
) -> User | None:
    """可选鉴权：登录着就返回用户，否则返回 None（游客），**绝不抛 401**。

    只给需要“登录/游客双轨”的接口用（POST /chat 与 GET /chunks/{id}）。凭据缺失、解码失败、
    用户不存在或已禁用一律降级为游客而不报错——一个过期 token 不该让游客问答直接
    失败；而“禁用用户当游客使”在本项目无风险：游客能做的事严格是登录态的子集。
    """
    return await _resolve_user(session, credentials)


OptionalUser = Annotated[User | None, Depends(get_optional_user)]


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
