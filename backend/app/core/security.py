"""安全相关：密码哈希(Argon2) + JWT 令牌签发/校验（RS256 非对称签名）+ 静态密钥加解密(Fernet)。"""
from __future__ import annotations

import base64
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
from cryptography.fernet import Fernet, InvalidToken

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


# ---------- 静态密钥加解密（API key 等代密；存库只落密文，回显永远 masked） ----------
@lru_cache
def _fernet() -> Fernet:
    """由 SECRET_KEY 派生 Fernet 密钥（sha256 → url-safe base64 的 32 字节）。

    可逆所以用加密而非哈希：保存连通性校验需要拿明文调上游 API。
    代价：SECRET_KEY 轮换后存量密文解不开（decrypt_secret 抛错），需超管重填；
    本项目无密钥恢复需求，接受该代价，不另做密钥轮换机制。
    """
    key = base64.urlsafe_b64encode(hashlib.sha256(settings.secret_key.encode()).digest())
    return Fernet(key)


def encrypt_secret(plaintext: str) -> str:
    """加密待存库的密钥类明文，返回可存 TEXT 的 str。"""
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt_secret(token: str) -> str:
    """解密；篡改/密钥变更都表现为 InvalidToken → 抛 ValueError（调用方当作未配置处理）。"""
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise ValueError("密钥解密失败（SECRET_KEY 可能已变更，需重新填写）") from exc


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
