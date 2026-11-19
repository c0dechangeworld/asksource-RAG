"""认证业务逻辑：注册、登录、签发/刷新/吊销令牌。"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from common.core.config import settings
from api_service.security import (
    TokenDecodeError,
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    hash_token,
    verify_password,
)
from common.models.refresh_token import RefreshToken
from common.models.user import User
from common.repositories.user_repo import RefreshTokenRepository, UserRepository


# ---------- 业务异常（路由层负责转 HTTP）----------
class AuthError(Exception):
    """认证相关业务错误基类。"""

    def __init__(self, message: str, code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class CredentialsError(AuthError):
    def __init__(self, message: str = "用户名或密码错误") -> None:
        super().__init__(message, code=401)


@dataclass
class TokenBundle:
    access_token: str
    refresh_token: str
    expires_in: int


class AuthService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self.users = UserRepository(session)
        self.tokens = RefreshTokenRepository(session)

    # ---------- 注册 ----------
    async def register(
        self,
        *,
        username: str,
        email: str,
        password: str,
        phone: str | None = None,
        nickname: str | None = None,
    ) -> User:
        if await self.users.get_by_username(username):
            raise AuthError("用户名已存在", code=409)
        if await self.users.get_by_email(email):
            raise AuthError("邮箱已被注册", code=409)
        if phone and await self.users.get_by_phone(phone):
            raise AuthError("手机号已被注册", code=409)

        user = User(
            username=username,
            email=email,
            phone=phone,
            nickname=nickname,
            hashed_password=hash_password(password),
            # 注册为自助操作，无登录用户，审计字段记为系统
            create_user_id=0,
            create_by="system",
        )
        return await self.users.create(user)

    # ---------- 登录 ----------
    async def authenticate(self, *, account: str, password: str) -> User:
        """支持用户名、邮箱或手机号登录。"""
        user = (
            await self.users.get_by_username(account)
            or await self.users.get_by_email(account)
            or await self.users.get_by_phone(account)
        )
        # 即使用户不存在也执行一次哈希校验，降低用户枚举的时序差异
        if not user:
            hash_password(password)
            raise CredentialsError()
        if not verify_password(password, user.hashed_password):
            raise CredentialsError()
        if not user.is_active:
            raise AuthError("账号已被禁用", code=403)
        user.last_login_at = datetime.now(timezone.utc).replace(tzinfo=None)
        await self._session.flush()
        return user

    # ---------- 签发令牌对 ----------
    async def issue_tokens(self, user: User) -> TokenBundle:
        jti = uuid.uuid4().hex
        refresh_plain = create_refresh_token(jti=jti, subject=user.id)
        expires_at = datetime.now(timezone.utc) + timedelta(
            days=settings.refresh_token_expire_days
        )
        await self.tokens.create(
            RefreshToken(
                jti=jti,
                token_hash=hash_token(refresh_plain),
                user_id=user.id,
                expires_at=expires_at.replace(tzinfo=None),
                # 令牌由登录/刷新流程自动签发，审计字段记为系统
                create_user_id=0,
                create_by="system",
            )
        )
        access = create_access_token(subject=user.id, extra_claims={"username": user.username})
        return TokenBundle(
            access_token=access,
            refresh_token=refresh_plain,
            expires_in=settings.access_token_expire_minutes * 60,
        )

    # ---------- 刷新令牌（旋转）----------
    async def refresh(self, refresh_token: str) -> tuple[User, TokenBundle]:
        payload = self._decode_refresh(refresh_token)
        jti = payload.get("jti")
        record = await self.tokens.get_by_jti(jti)
        if not record or record.revoked:
            raise CredentialsError("刷新令牌无效或已被吊销")
        if hash_token(refresh_token) != record.token_hash:
            raise CredentialsError("刷新令牌校验失败")
        if record.expires_at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc):
            raise CredentialsError("刷新令牌已过期")

        user = await self.users.get_by_id(record.user_id)
        if not user or not user.is_active:
            raise CredentialsError()

        # 令牌旋转：旧的立即吊销，签发新的一对
        record.revoked = True
        await self._session.flush()
        bundle = await self.issue_tokens(user)
        return user, bundle

    # ---------- 登出（吊销指定刷新令牌）----------
    async def logout(self, refresh_token: str) -> None:
        payload = self._decode_refresh(refresh_token)
        record = await self.tokens.get_by_jti(payload.get("jti"))
        if record and not record.revoked:
            record.revoked = True
            await self._session.flush()

    # ---------- 内部 ----------
    def _decode_refresh(self, token: str) -> dict:
        try:
            return decode_token(token, expected_type="refresh")
        except TokenDecodeError as exc:
            raise CredentialsError(str(exc)) from exc
