"""系统设置路由：超管专属的 AI 服务端点配置（嵌入 + LLM + 重排序 + VLM 四域同构）。

配置域统一（2026-11）：旧的 per-provider embedding API key 端点（GET/PUT
/embedding-api-key）随 provider 注册表退役；四域都是"API 地址 + Key + 模型"的
命名端点清单——可存多条，同时只选用一条（PUT /{domain}-active）。

prefix 挂靠 /kb/v1 之下而非新开服务前缀：网关与 Vite 代理按服务前缀（/api/auth、
/api/kb）分流，新开 /api/system 需同步改两处代理；系统设置与知识库嵌入强相关，
借 kb 前缀落地，路径段 /system 划清领域，将来真要独立服务再整体搬走也不难。

权限：全部端点挂 SuperUser 依赖（JWT 认证 + is_superuser），非超管一律 403；
密钥读接口不返回明文（见 schemas.system 各 Out 模型的 masked 字段）。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from api_service.deps import DBSession, SuperUser
from common.schemas.system import (
    ActiveEndpointIn,
    EmbeddingEndpointOut,
    EndpointCreate,
    EndpointOut,
    EndpointUpdate,
)
from common.services.embedding_config_service import EmbeddingConfigService
from api_service.services.llm_config_service import LlmConfigService
from api_service.services.rerank_config_service import RerankConfigService
from common.services.vlm_config_service import VlmConfigService  # 住在 common：vector 侧也要读（见该模块注释）
from common.services.system_setting_service import SystemSettingError

router = APIRouter(prefix="/kb/v1/system", tags=["system"])


def _to_http(exc: SystemSettingError) -> HTTPException:
    return HTTPException(status_code=exc.code, detail=exc.message)


# ==================== 嵌入端点配置 ====================
@router.get(
    "/embedding-endpoints",
    response_model=list[EmbeddingEndpointOut],
    summary="嵌入端点清单（key masked，地址/模型/实测维度明文）",
)
async def list_embedding_endpoints(
    user: SuperUser, session: DBSession
) -> list[EmbeddingEndpointOut]:
    rows = await EmbeddingConfigService(session).list_endpoints()
    return [EmbeddingEndpointOut(**r) for r in rows]


@router.post(
    "/embedding-endpoints",
    status_code=status.HTTP_201_CREATED,
    summary="新增嵌入端点（实发最小 embeddings 校验通过才落库并实测维度；首条自动置选用）",
)
async def create_embedding_endpoint(
    payload: EndpointCreate, user: SuperUser, session: DBSession
) -> dict[str, str]:
    service = EmbeddingConfigService(session)
    try:
        eid = await service.create(
            label=payload.label, base_url=payload.base_url, model=payload.model,
            api_key=payload.api_key, actor_id=user.id, actor_name=user.username,
        )
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return {"id": eid}


@router.put(
    "/embedding-endpoints/{endpoint_id}",
    summary="更新嵌入端点（api_key 置空=沿用旧 key；重新校验不过则旧配置原样保留）",
)
async def update_embedding_endpoint(
    endpoint_id: str, payload: EndpointUpdate, user: SuperUser, session: DBSession
) -> dict[str, str]:
    service = EmbeddingConfigService(session)
    try:
        await service.update(
            endpoint_id,
            label=payload.label, base_url=payload.base_url, model=payload.model,
            api_key=payload.api_key, actor_id=user.id, actor_name=user.username,
        )
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return {"id": endpoint_id}


@router.delete(
    "/embedding-endpoints/{endpoint_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除嵌入端点（删的是选用位则自动顺延；已有库不受影响，重摄需维度匹配）",
)
async def delete_embedding_endpoint(
    endpoint_id: str, user: SuperUser, session: DBSession
) -> None:
    service = EmbeddingConfigService(session)
    try:
        await service.delete(endpoint_id, actor_id=user.id, actor_name=user.username)
    except SystemSettingError as exc:
        raise _to_http(exc) from exc


@router.put(
    "/embedding-active",
    summary="切换选用的嵌入端点（此后摄取用这条；新维度与老库不符会被装配层拦截）",
)
async def set_embedding_active(
    payload: ActiveEndpointIn, user: SuperUser, session: DBSession
) -> dict[str, str]:
    service = EmbeddingConfigService(session)
    try:
        await service.set_default(payload.id, actor_id=user.id, actor_name=user.username)
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return {"id": payload.id}


# ==================== LLM 端点配置 ====================
@router.get(
    "/llm-endpoints",
    response_model=list[EndpointOut],
    summary="LLM 端点清单（key masked，地址/模型明文）",
)
async def list_llm_endpoints(user: SuperUser, session: DBSession) -> list[EndpointOut]:
    return [EndpointOut(**e) for e in await LlmConfigService(session).list_endpoints()]


@router.post(
    "/llm-endpoints",
    status_code=status.HTTP_201_CREATED,
    summary="新增 LLM 端点（实发最小 chat 校验通过才落库；首条自动置选用）",
)
async def create_llm_endpoint(
    payload: EndpointCreate, user: SuperUser, session: DBSession
) -> dict[str, str]:
    service = LlmConfigService(session)
    try:
        eid = await service.create(
            label=payload.label, base_url=payload.base_url, model=payload.model,
            api_key=payload.api_key, actor_id=user.id, actor_name=user.username,
        )
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return {"id": eid}


@router.put(
    "/llm-endpoints/{endpoint_id}",
    summary="更新 LLM 端点（api_key 置空=沿用旧 key；重新校验不过则旧配置原样保留）",
)
async def update_llm_endpoint(
    endpoint_id: str, payload: EndpointUpdate, user: SuperUser, session: DBSession
) -> dict[str, str]:
    service = LlmConfigService(session)
    try:
        await service.update(
            endpoint_id,
            label=payload.label, base_url=payload.base_url, model=payload.model,
            api_key=payload.api_key, actor_id=user.id, actor_name=user.username,
        )
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return {"id": endpoint_id}


@router.delete(
    "/llm-endpoints/{endpoint_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除 LLM 端点（删的是选用位则自动顺延）",
)
async def delete_llm_endpoint(
    endpoint_id: str, user: SuperUser, session: DBSession
) -> None:
    service = LlmConfigService(session)
    try:
        await service.delete(endpoint_id, actor_id=user.id, actor_name=user.username)
    except SystemSettingError as exc:
        raise _to_http(exc) from exc


@router.put(
    "/llm-active",
    summary="切换选用的 LLM 端点（问答生成用这条）",
)
async def set_llm_active(
    payload: ActiveEndpointIn, user: SuperUser, session: DBSession
) -> dict[str, str]:
    service = LlmConfigService(session)
    try:
        await service.set_default(payload.id, actor_id=user.id, actor_name=user.username)
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return {"id": payload.id}


# ==================== 重排序端点配置 ====================
# 消费链现状：检索侧重排尚未接线，本域先把清单与选用位存好
@router.get(
    "/rerank-endpoints",
    response_model=list[EndpointOut],
    summary="重排序端点清单（key masked，地址/模型明文）",
)
async def list_rerank_endpoints(user: SuperUser, session: DBSession) -> list[EndpointOut]:
    return [EndpointOut(**e) for e in await RerankConfigService(session).list_endpoints()]


@router.post(
    "/rerank-endpoints",
    status_code=status.HTTP_201_CREATED,
    summary="新增重排序端点（实发最小 rerank 校验通过才落库；首条自动置选用）",
)
async def create_rerank_endpoint(
    payload: EndpointCreate, user: SuperUser, session: DBSession
) -> dict[str, str]:
    service = RerankConfigService(session)
    try:
        eid = await service.create(
            label=payload.label, base_url=payload.base_url, model=payload.model,
            api_key=payload.api_key, actor_id=user.id, actor_name=user.username,
        )
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return {"id": eid}


@router.put(
    "/rerank-endpoints/{endpoint_id}",
    summary="更新重排序端点（api_key 置空=沿用旧 key；重新校验不过则旧配置原样保留）",
)
async def update_rerank_endpoint(
    endpoint_id: str, payload: EndpointUpdate, user: SuperUser, session: DBSession
) -> dict[str, str]:
    service = RerankConfigService(session)
    try:
        await service.update(
            endpoint_id,
            label=payload.label, base_url=payload.base_url, model=payload.model,
            api_key=payload.api_key, actor_id=user.id, actor_name=user.username,
        )
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return {"id": endpoint_id}


@router.delete(
    "/rerank-endpoints/{endpoint_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除重排序端点（删的是选用位则自动顺延）",
)
async def delete_rerank_endpoint(
    endpoint_id: str, user: SuperUser, session: DBSession
) -> None:
    service = RerankConfigService(session)
    try:
        await service.delete(endpoint_id, actor_id=user.id, actor_name=user.username)
    except SystemSettingError as exc:
        raise _to_http(exc) from exc


@router.put(
    "/rerank-active",
    summary="切换选用的重排序端点（检索侧重排接线后消费这条）",
)
async def set_rerank_active(
    payload: ActiveEndpointIn, user: SuperUser, session: DBSession
) -> dict[str, str]:
    service = RerankConfigService(session)
    try:
        await service.set_default(payload.id, actor_id=user.id, actor_name=user.username)
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return {"id": payload.id}


# ==================== VLM（视觉模型）端点配置 ====================
# 消费链：PDF 摄取的 VisionExtractor（vector_service/vision.py 实现，chunk 经内部 REST 用）
@router.get(
    "/vlm-endpoints",
    response_model=list[EndpointOut],
    summary="VLM 端点清单（key masked，地址/模型明文）",
)
async def list_vlm_endpoints(user: SuperUser, session: DBSession) -> list[EndpointOut]:
    return [EndpointOut(**e) for e in await VlmConfigService(session).list_endpoints()]


@router.post(
    "/vlm-endpoints",
    status_code=status.HTTP_201_CREATED,
    summary="新增 VLM 端点（实发最小带图 chat 校验通过才落库；首条自动置选用）",
)
async def create_vlm_endpoint(
    payload: EndpointCreate, user: SuperUser, session: DBSession
) -> dict[str, str]:
    service = VlmConfigService(session)
    try:
        eid = await service.create(
            label=payload.label, base_url=payload.base_url, model=payload.model,
            api_key=payload.api_key, actor_id=user.id, actor_name=user.username,
        )
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return {"id": eid}


@router.put(
    "/vlm-endpoints/{endpoint_id}",
    summary="更新 VLM 端点（api_key 置空=沿用旧 key；重新校验不过则旧配置原样保留）",
)
async def update_vlm_endpoint(
    endpoint_id: str, payload: EndpointUpdate, user: SuperUser, session: DBSession
) -> dict[str, str]:
    service = VlmConfigService(session)
    try:
        await service.update(
            endpoint_id,
            label=payload.label, base_url=payload.base_url, model=payload.model,
            api_key=payload.api_key, actor_id=user.id, actor_name=user.username,
        )
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return {"id": endpoint_id}


@router.delete(
    "/vlm-endpoints/{endpoint_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除 VLM 端点（删的是选用位则自动顺延）",
)
async def delete_vlm_endpoint(
    endpoint_id: str, user: SuperUser, session: DBSession
) -> None:
    service = VlmConfigService(session)
    try:
        await service.delete(endpoint_id, actor_id=user.id, actor_name=user.username)
    except SystemSettingError as exc:
        raise _to_http(exc) from exc


@router.put(
    "/vlm-active",
    summary="切换选用的 VLM 端点（PDF 摄取的视觉转写就用这条；未登记则不转写）",
)
async def set_vlm_active(
    payload: ActiveEndpointIn, user: SuperUser, session: DBSession
) -> dict[str, str]:
    service = VlmConfigService(session)
    try:
        await service.set_default(payload.id, actor_id=user.id, actor_name=user.username)
    except SystemSettingError as exc:
        raise _to_http(exc) from exc
    return {"id": payload.id}
