"""服务间内部鉴权：共享密钥头（chunk / vector 两个内部服务用）。

这两个服务不映射宿主机端口、不经 Nginx，只在 compose 内部网络可达。仍然要鉴权的原因很
具体：vector 服务的入口一旦被内部误调（或未来有人手滑 expose 出去），烧的是真金白银的
embedding 配额，而不是一个可回滚的读操作。

刻意不做 JWT/用户上下文：这些调用没有"当前登录用户"，文档的审计归属早在建档时定好了。
"""
from __future__ import annotations

import hmac

from fastapi import Header, HTTPException, status

from common.core.config import settings

# 请求头名。与 ingest_client 的发送侧同源，改一处必须改两处
INTERNAL_TOKEN_HEADER = "X-Internal-Token"


async def require_internal_token(
    x_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
) -> None:
    """校验内部调用凭据；未配置密钥时放行（本地开发零配置，生产由 compose 强制注入）。

    比较用 hmac.compare_digest 而非常量 ==：虽然这里是定长随机串、时序侧信道基本无意义，
    但"token 比较用常量时间"是无需思考就该遵守的默认，不值得为省事留一个反例。
    """
    expected = settings.internal_api_token
    if not expected:
        return
    if not x_internal_token or not hmac.compare_digest(x_internal_token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="内部调用凭据无效",
            headers={"X-Internal-Token": "required"},
        )
