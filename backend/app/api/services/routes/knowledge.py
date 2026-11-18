"""知识库与文档的 CRUD 路由。全部端点需登录，且仅库 Owner 可操作。"""
from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, UploadFile, status

from app.api.deps import CurrentUser, DBSession
from app.core.config import settings
from app.core.file_store import DEFAULT_CHUNK_SIZE
from app.schemas.knowledge import (
    DocumentOut,
    DocumentUpdate,
    DocumentUpload,
    KnowledgeBaseCreate,
    KnowledgeBaseOut,
    KnowledgeBaseUpdate,
)
from app.schemas.token import MessageOut
from app.services.document_processor import ingest_document_pipeline
from app.services.kb_service import KbError, KnowledgeService
from app.tasks.kb_vector import delete_vectors_for_doc, drop_collection_for_kb, ensure_collection_for_kb

# 完整路径 = /api(网关) + /kb(服务) + /v1(本服务版本) + 具体端点
# 当前挂在 auth 应用内，chunk 微服务(8001)落地后整组迁出
router = APIRouter(prefix="/kb/v1", tags=["knowledge"])


def _to_http(exc: KbError) -> HTTPException:
    return HTTPException(status_code=exc.code, detail=exc.message)


def get_kb_service(session: DBSession) -> KnowledgeService:
    return KnowledgeService(session)


def _basename(name: str) -> str:
    """取纯文件名，剥离任何目录成分(兼容 / 与 \\)，防路径注入。"""
    return PurePosixPath(name.replace("\\", "/")).name


def _derive_type(name: str) -> str:
    """从扩展名派生 file_type(小写、去点)；无扩展名返回空串。"""
    return PurePosixPath(name).suffix.lower().lstrip(".")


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
    summary="更新知识库名称/描述/可见性",
)
async def update_kb(kb_id: int, payload: KnowledgeBaseUpdate, session: DBSession, current_user: CurrentUser):
    service = get_kb_service(session)
    try:
        kb = await service.update_kb(
            user=current_user,
            kb_id=kb_id,
            name=payload.name,
            description=payload.description,
            visibility=payload.visibility,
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
    "/bases/{kb_id}/documents/upload",
    response_model=DocumentOut,
    status_code=status.HTTP_202_ACCEPTED,
    summary="上传文档（multipart：流式落盘+建档；解析/切分/嵌入流水线待接）",
)
async def upload_document(
    kb_id: int,
    background_tasks: BackgroundTasks,
    session: DBSession,
    current_user: CurrentUser,
    file: Annotated[UploadFile, File(description="待上传的文档文件")],
    payload: Annotated[DocumentUpload, Form()],
):
    # 名称：payload 显指定优先，否则用上传文件名；一律净化为基名防路径注入。
    name = _basename(payload.name or file.filename or "")
    if not name:
        raise HTTPException(status_code=422, detail="文件名为空，无法建档")
    file_type = _derive_type(name)
    if not file_type:
        raise HTTPException(status_code=415, detail="无法从文件名确定类型，请携带扩展名")
    allowed = settings.allowed_extension_set
    if allowed and file_type not in allowed:
        raise HTTPException(
            status_code=415,
            detail=f"不支持的文件类型 .{file_type}，允许：{', '.join(sorted(allowed))}",
        )

    async def chunks():
        while True:
            chunk = await file.read(DEFAULT_CHUNK_SIZE)
            if not chunk:
                break
            yield chunk

    service = get_kb_service(session)
    try:
        doc = await service.upload_document(
            user=current_user, kb_id=kb_id, name=name, file_type=file_type, chunks=chunks()
        )
    except KbError as exc:
        raise _to_http(exc) from exc
    finally:
        await file.close()
    # 首次有文档入库：提交后懒建 collection（幂等·尽力而为；写向量阶段会再兜底）
    background_tasks.add_task(ensure_collection_for_kb, kb_id)
    # immediate_index=True：在请求会话内同步跑完流水线（小文档“返回即就绪”）；
    # 失败不阻断上传——处理器已把 status/error 落在文档行上，快照重读透出。
    # False：仅登记+落盘，后台作业由用户手动摄取或后续自动触发驱动。
    if payload.immediate_index:
        await ingest_document_pipeline(doc.id, session=session)
        await session.refresh(doc)
    return DocumentOut.model_validate(doc)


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


@router.post(
    "/documents/{doc_id}/ingest",
    response_model=DocumentOut,
    status_code=status.HTTP_202_ACCEPTED,
    summary="摄取文档（解析→切分→嵌入→入库，后台作业；返回复位后的快照）",
)
async def ingest_document(
    doc_id: int,
    background_tasks: BackgroundTasks,
    session: DBSession,
    current_user: CurrentUser,
):
    # 验归属 + 拒在途 + 复位 pending；流水线在响应提交后的后台作业里跑
    # （FastAPI 先执行依赖 teardown 的 commit，再跑 BackgroundTasks，自开会话读得到）。
    service = get_kb_service(session)
    try:
        doc = await service.prepare_ingest(user=current_user, doc_id=doc_id)
    except KbError as exc:
        raise _to_http(exc) from exc
    background_tasks.add_task(ingest_document_pipeline, doc.id)
    return DocumentOut.model_validate(doc)


@router.delete(
    "/documents/{doc_id}",
    response_model=MessageOut,
    summary="删除文档（软删除，级联切片；清理上传文件与向量）",
)
async def delete_document(doc_id: int, background_tasks: BackgroundTasks, session: DBSession, current_user: CurrentUser):
    service = get_kb_service(session)
    try:
        doc = await service.delete_document(user=current_user, doc_id=doc_id)
    except KbError as exc:
        raise _to_http(exc) from exc
    # 提交后异步清该文档向量（与删库 drop collection 同款尽力而为）；向量层未启用自动跳过
    background_tasks.add_task(delete_vectors_for_doc, doc.kb_id, doc.id)
    return MessageOut(detail="文档已删除")
