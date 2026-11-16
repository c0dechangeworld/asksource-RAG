"""知识库与文档的 CRUD 路由。全部端点需登录，且仅库 Owner 可操作。"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, UploadFile, status

from app.api.deps import CurrentUser, DBSession
from app.schemas.knowledge import (
    DocumentCreate,
    DocumentOut,
    DocumentUpdate,
    DocumentUpload,
    KnowledgeBaseCreate,
    KnowledgeBaseOut,
    KnowledgeBaseUpdate,
)
from app.schemas.token import MessageOut
from app.services.kb_service import KbError, KnowledgeService
from app.tasks.kb_vector import drop_collection_for_kb, ensure_collection_for_kb

# 完整路径 = /api(网关) + /kb(服务) + /v1(本服务版本) + 具体端点
# 当前挂在 auth 应用内，chunk 微服务(8001)落地后整组迁出
router = APIRouter(prefix="/kb/v1", tags=["knowledge"])


def _to_http(exc: KbError) -> HTTPException:
    return HTTPException(status_code=exc.code, detail=exc.message)


def get_kb_service(session: DBSession) -> KnowledgeService:
    return KnowledgeService(session)


# ==================== 知识库 ====================
@router.post(
    "/bases",
    response_model=KnowledgeBaseOut,
    status_code=status.HTTP_201_CREATED,
    summary="创建知识库",
)
async def create_kb(payload: KnowledgeBaseCreate, session: DBSession, current_user: CurrentUser):
    service = get_kb_service(session)
    try:
        kb = await service.create_kb(
            user=current_user,
            name=payload.name,
            description=payload.description,
            embedding_model=payload.embedding_model,
        )
    except KbError as exc:
        raise _to_http(exc) from exc
    return KnowledgeBaseOut.model_validate(kb)


@router.get(
    "/bases",
    response_model=list[KnowledgeBaseOut],
    summary="我的知识库列表",
)
async def list_kbs(session: DBSession, current_user: CurrentUser):
    kbs = await get_kb_service(session).list_kbs(user=current_user)
    return [KnowledgeBaseOut.model_validate(kb) for kb in kbs]


@router.get(
    "/bases/{kb_id}",
    response_model=KnowledgeBaseOut,
    summary="知识库详情",
)
async def get_kb(kb_id: int, session: DBSession, current_user: CurrentUser):
    service = get_kb_service(session)
    try:
        kb = await service.get_kb(user=current_user, kb_id=kb_id)
    except KbError as exc:
        raise _to_http(exc) from exc
    return KnowledgeBaseOut.model_validate(kb)


@router.patch(
    "/bases/{kb_id}",
    response_model=KnowledgeBaseOut,
    summary="更新知识库名称/描述",
)
async def update_kb(kb_id: int, payload: KnowledgeBaseUpdate, session: DBSession, current_user: CurrentUser):
    service = get_kb_service(session)
    try:
        kb = await service.update_kb(
            user=current_user, kb_id=kb_id, name=payload.name, description=payload.description
        )
    except KbError as exc:
        raise _to_http(exc) from exc
    return KnowledgeBaseOut.model_validate(kb)


@router.delete(
    "/bases/{kb_id}",
    response_model=MessageOut,
    summary="删除知识库（软删除，级联文档与切片）",
)
async def delete_kb(kb_id: int, background_tasks: BackgroundTasks, session: DBSession, current_user: CurrentUser):
    service = get_kb_service(session)
    try:
        await service.delete_kb(user=current_user, kb_id=kb_id)
    except KbError as exc:
        raise _to_http(exc) from exc
    # 事务提交后物理 drop 该库 collection（决策③）；向量层未启用则自动跳过
    background_tasks.add_task(drop_collection_for_kb, kb_id)
    return MessageOut(detail="知识库已删除")


# ==================== 文档 ====================
@router.get(
    "/bases/{kb_id}/documents",
    response_model=list[DocumentOut],
    summary="库内文档列表",
)
async def list_documents(kb_id: int, session: DBSession, current_user: CurrentUser):
    service = get_kb_service(session)
    try:
        docs = await service.list_documents(user=current_user, kb_id=kb_id)
    except KbError as exc:
        raise _to_http(exc) from exc
    return [DocumentOut.model_validate(d) for d in docs]


@router.post(
    "/bases/{kb_id}/documents",
    response_model=DocumentOut,
    status_code=status.HTTP_201_CREATED,
    summary="登记文档（库内禁止同名，重名则 409；文件上传流水线后续接入）",
)
async def register_document(
    kb_id: int, payload: DocumentCreate, background_tasks: BackgroundTasks,
    session: DBSession, current_user: CurrentUser,
):
    service = get_kb_service(session)
    try:
        doc = await service.register_document(
            user=current_user,
            kb_id=kb_id,
            name=payload.name,
            file_type=payload.file_type,
            file_size=payload.file_size,
            file_hash=payload.file_hash,
        )
    except KbError as exc:
        raise _to_http(exc) from exc
    # 首次有文档入库：提交后懒建 collection（幂等·尽力而为；写向量阶段会再兜底）
    background_tasks.add_task(ensure_collection_for_kb, kb_id)
    return DocumentOut.model_validate(doc)


@router.post(
    "/bases/{kb_id}/documents/upload",
    response_model=DocumentOut,
    status_code=status.HTTP_202_ACCEPTED,
    summary="上传文档（multipart；immediate_index 控制同步入库 or 异步流水线）",
)
async def upload_document(
    kb_id: int,
    session: DBSession,
    current_user: CurrentUser,
    file: Annotated[UploadFile, File(description="待上传的文档文件")],
    payload: Annotated[DocumentUpload, Form()],
):
    """上传端点——仅接口契约，流水线实现待号令。

    规划语义：服务端从 file 派生 name/file_type/file_size/file_hash，登记 kb_documents
    并落盘；payload.immediate_index=True 则同步跑完解析/切分/嵌入入库后返回 ready 文档，
    =False 则投递后台作业、立即以 202 返回 pending 文档。当前两者均未实现。
    """
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="上传入库流水线尚未实现（解析/切分/向量入库待接）",
    )


@router.get(
    "/documents/{doc_id}",
    response_model=DocumentOut,
    summary="文档详情",
)
async def get_document(doc_id: int, session: DBSession, current_user: CurrentUser):
    service = get_kb_service(session)
    try:
        doc = await service.get_document(user=current_user, doc_id=doc_id)
    except KbError as exc:
        raise _to_http(exc) from exc
    return DocumentOut.model_validate(doc)


@router.patch(
    "/documents/{doc_id}",
    response_model=DocumentOut,
    summary="文档重命名",
)
async def rename_document(
    doc_id: int, payload: DocumentUpdate, session: DBSession, current_user: CurrentUser
):
    service = get_kb_service(session)
    try:
        doc = await service.rename_document(user=current_user, doc_id=doc_id, name=payload.name)
    except KbError as exc:
        raise _to_http(exc) from exc
    return DocumentOut.model_validate(doc)


@router.delete(
    "/documents/{doc_id}",
    response_model=MessageOut,
    summary="删除文档（软删除，级联切片）",
)
async def delete_document(doc_id: int, session: DBSession, current_user: CurrentUser):
    service = get_kb_service(session)
    try:
        await service.delete_document(user=current_user, doc_id=doc_id)
    except KbError as exc:
        raise _to_http(exc) from exc
    return MessageOut(detail="文档已删除")
