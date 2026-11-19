"""认证相关路由：注册、登录、刷新、登出、当前用户。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from api_service.deps import CurrentUser, DBSession
from common.schemas.token import MessageOut, RefreshRequest, TokenPair
from common.schemas.user import UserCreate, UserLogin, UserOut
from api_service.services.auth_service import AuthError, AuthService

# 完整路径 = /api(网关) + /auth(服务) + /v1(本服务版本) + 具体端点
router = APIRouter(prefix="/auth/v1", tags=["auth"])


def _to_http(exc: AuthError) -> HTTPException:
    return HTTPException(status_code=exc.code, detail=exc.message)


def get_auth_service(session: DBSession) -> AuthService:
    return AuthService(session)


@router.post(
    "/register",
    response_model=UserOut,
    status_code=status.HTTP_201_CREATED,
    summary="注册新用户",
)
async def register(payload: UserCreate, session: DBSession) -> UserOut:
    service = AuthService(session)
    try:
        user = await service.register(
            username=payload.username,
            email=payload.email,
            password=payload.password,
            phone=payload.phone,
            nickname=payload.nickname,
        )
    except AuthError as exc:
        raise _to_http(exc) from exc
    return UserOut.model_validate(user)


@router.post(
    "/login",
    response_model=TokenPair,
    summary="登录（用户名、邮箱或手机号）",
)
async def login(payload: UserLogin, session: DBSession) -> TokenPair:
    service = AuthService(session)
    try:
        user = await service.authenticate(account=payload.account, password=payload.password)
        bundle = await service.issue_tokens(user)
    except AuthError as exc:
        raise _to_http(exc) from exc
    return TokenPair(**bundle.__dict__)


@router.post(
    "/refresh",
    response_model=TokenPair,
    summary="用刷新令牌换取新的令牌对（令牌旋转）",
)
async def refresh(payload: RefreshRequest, session: DBSession) -> TokenPair:
    service = AuthService(session)
    try:
        _, bundle = await service.refresh(payload.refresh_token)
    except AuthError as exc:
        raise _to_http(exc) from exc
    return TokenPair(**bundle.__dict__)


@router.post(
    "/logout",
    response_model=MessageOut,
    summary="登出（吊销刷新令牌）",
)
async def logout(payload: RefreshRequest, session: DBSession) -> MessageOut:
    service = AuthService(session)
    try:
        await service.logout(payload.refresh_token)
    except AuthError as exc:
        raise _to_http(exc) from exc
    return MessageOut(detail="已登出")


@router.get(
    "/me",
    response_model=UserOut,
    summary="获取当前登录用户",
)
async def me(current_user: CurrentUser) -> UserOut:
    return UserOut.model_validate(current_user)
