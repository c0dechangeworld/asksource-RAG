"""安全相关：密码哈希(Argon2) + JWT 令牌签发/校验（RS256 非对称签名）。"""
from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

from app.core.config import settings

# Argon2 密码哈希器（time/memory/parallelism 取合理默认）
_ph = PasswordHasher()


# ---------- 密码 ----------
def hash_password(password: str) -> str:
    """对明文密码做 Argon2 哈希。"""
    return _ph.hash(password)


def verify_password(password: str, hashed: str) -> bool:
    """校验明文密码是否匹配哈希。"""
    try:
        return _ph.verify(hashed, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def needs_rehash(hashed: str) -> bool:
    """哈希参数变化时提示重新哈希。"""
    try:
        return _ph.check_needs_rehash(hashed)
    except InvalidHashError:
        return True


# ---------- 令牌 ----------
@lru_cache
def _private_key() -> str:
    """读取 RSA 私钥（仅签发方持有，绝不出网）。"""
    return Path(settings.jwt_private_key_path).read_text(encoding="utf-8")


@lru_cache
def _public_key() -> str:
    """读取 RSA 公钥（可分发给其他服务独立验证令牌）。"""
    return Path(settings.jwt_public_key_path).read_text(encoding="utf-8")


def generate_refresh_token_plain() -> str:
    """生成一个高熵的刷新令牌明文（存哈希前返回给客户端）。"""
    return secrets.token_urlsafe(48)


def hash_token(token: str) -> str:
    """对令牌做 sha256 摘要，用于数据库中安全存储刷新令牌。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_access_token(subject: str | int, extra_claims: dict[str, Any] | None = None) -> str:
    """签发访问令牌，sub 通常为用户 id。"""
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": str(subject),
        "type": "access",
        "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_expire_minutes),
        "jti": uuid.uuid4().hex,
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, _private_key(), algorithm=settings.jwt_algorithm)


def create_refresh_token(jti: str, subject: str | int) -> str:
    """签发刷新令牌。jti 与数据库中的刷新记录一一对应，便于吊销。"""
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": str(subject),
        "type": "refresh",
        "iat": now,
        "exp": now + timedelta(days=settings.refresh_token_expire_days),
        "jti": jti,
    }
    return jwt.encode(payload, _private_key(), algorithm=settings.jwt_algorithm)


class TokenDecodeError(Exception):
    """令牌无效/过期。"""


def decode_token(token: str, expected_type: str) -> dict[str, Any]:
    """解码并校验令牌类型，失败抛 TokenDecodeError。"""
    try:
        payload = jwt.decode(
            token,
            _public_key(),
            algorithms=[settings.jwt_algorithm],
        )
    except jwt.PyJWTError as exc:  # 过期、签名错误等统一处理
        raise TokenDecodeError("令牌无效或已过期") from exc
    if payload.get("type") != expected_type:
        raise TokenDecodeError("令牌类型不匹配")
    return payload
