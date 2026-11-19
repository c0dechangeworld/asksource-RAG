"""用户相关的请求/响应模型。"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


def _validate_phone(phone: str) -> str:
    """手机号：可选，填写时需为 11 位数字且以 1 开头。"""
    if phone and (not phone.isdigit() or len(phone) != 11 or not phone.startswith("1")):
        raise ValueError("手机号格式不正确")
    return phone


def _validate_password_strength(password: str) -> str:
    """密码至少 8 位，且需同时包含大写、小写字母与数字。"""
    if len(password) < 8:
        raise ValueError("密码长度至少 8 位")
    if not any(c.islower() for c in password):
        raise ValueError("密码需包含小写字母")
    if not any(c.isupper() for c in password):
        raise ValueError("密码需包含大写字母")
    if not any(c.isdigit() for c in password):
        raise ValueError("密码需包含数字")
    return password


class UserBase(BaseModel):
    username: str = Field(..., min_length=3, max_length=64, examples=["alice"])
    email: EmailStr = Field(..., examples=["alice@example.com"])
    phone: str | None = Field(default=None, examples=["13800138000"])
    nickname: str | None = Field(default=None, max_length=64, examples=["爱丽丝"])


class UserCreate(UserBase):
    # 注册密码强度见 _validate_password_strength
    password: str = Field(..., min_length=8, max_length=128, examples=["Passw0rd123"])

    @field_validator("password")
    @classmethod
    def _check_password(cls, v: str) -> str:
        return _validate_password_strength(v)

    @field_validator("phone")
    @classmethod
    def _check_phone(cls, v: str | None) -> str | None:
        return _validate_phone(v or "")


class UserLogin(BaseModel):
    # 支持用户名、邮箱或手机号登录
    account: str = Field(..., examples=["alice"])
    password: str = Field(..., examples=["Passw0rd123"])


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    email: EmailStr
    phone: str | None
    nickname: str | None
    is_active: bool
    is_superuser: bool
    last_login_at: datetime | None
    create_time: datetime
    update_time: datetime
