"""令牌相关的请求/响应模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class TokenPair(BaseModel):
    """登录/注册成功后返回的双令牌。"""

    access_token: str
    refresh_token: str
    token_type: str = Field(default="bearer", examples=["bearer"])
    expires_in: int = Field(..., description="access_token 剩余有效秒数")


class RefreshRequest(BaseModel):
    refresh_token: str


class MessageOut(BaseModel):
    detail: str
