"""系统设置路由：超管专属的 AI 服务密钥管理。

prefix 挂靠 /kb/v1 之下而非新开服务前缀：网关与 Vite 代理按服务前缀（/api/auth、
/api/kb）分流，新开 /api/system 需同步改两处代理；系统设置与知识库嵌入强相关，
借 kb 前缀落地，路径段 /system 划清领域，将来真要独立服务再整体搬走也不难。

权限：全部端点挂 SuperUser 依赖（JWT 认证 + is_superuser），非超管一律 403；
密钥读接口不返回明文（见 schemas.system.ApiKeyStatusOut）。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from app.api.deps import DBSession, SuperUser
from app.schemas.system import ApiKeyStatusOut, ApiKeyUpdate, ApiKeyUpdatedOut
from app.services.system_setting_service import SystemSettingError, SystemSettingService

router = APIRouter(prefix="/kb/v1/system", tags=["system"])


def _to_http(exc: SystemSettingError) -> HTTPException:
    return HTTPException(status_code=exc.code, detail=exc.message)


@router.get(
    "/embedding-api-key",
    response_model=ApiKeyStatusOut,
    summary="查询 embedding provider 的 API Key 配置状态（masked）",
)
async def get_embedding_api_key(
    user: SuperUser,
    session: DBSession,
    provider: str = Query(default="siliconflow", max_length=32),
) -> ApiKeyStatusOut:
    masked, updated_at = await SystemSettingService(session).get_key_status(provider)
    return ApiKeyStatusOut(
        provider=provider,
        configured=masked is not None,
        masked=masked,
        updated_at=updated_at,
    )


@router.put(
    "/embedding-api-key",
    response_model=ApiKeyUpdatedOut,
    summary="保存 embedding provider 的 API Key（先连通性校验，通过才落库）",
)
async def put_embedding_api_key(
    payload: ApiKeyUpdate,
    user: SuperUser,
    session: DBSession,
) -> ApiKeyUpdatedOut:
    service = SystemSettingService(session)
    try:
        masked = await service.put_api_key(
            payload.provider, payload.api_key, actor_id=user.id, actor_name=user.username
        )
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return ApiKeyUpdatedOut(provider=payload.provider.strip().lower(), masked=masked)
