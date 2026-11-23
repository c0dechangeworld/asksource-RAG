"""知识库与文档的 CRUD 路由。除引用来源详情（GET /chunks/{id}，登录/游客都开放，按库可见性
放行）外，全部端点需登录，且仅库 Owner 可操作。

本服务**不跑摄取流水线**：解析切分在 chunk 服务、向量化入库在 vector 服务（三服务拆分）。
这里只负责把作业“受理”下来：对端接收也是毫秒级的（只做一次存在性检查就返回 202），
所以用户主动摄取走**同步触发**，接口能当场告知“对端没起来”而不是让人对着永久转圈的文档猜。
"""
from __future__ import annotations

import logging
from pathlib import PurePosixPath
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Query, UploadFile, status

from api_service.deps import CurrentUser, DBSession, OptionalUser
from common.core import ingest_client
from common.core.config import settings
from common.core.file_store import DEFAULT_CHUNK_SIZE
from common.schemas.knowledge import (
    ChunkOut,
    DocumentOut,
    DocumentUpdate,
    DocumentUpload,
    KnowledgeBaseCreate,
    KnowledgeBaseOut,
    KnowledgeBaseUpdate,
    PageDocumentOut,
)
from common.schemas.token import MessageOut
from api_service.services.kb_service import KbError, KnowledgeService
from api_service.tasks import delete_vectors_for_doc, drop_collection_for_kb, ensure_collection_for_kb

logger = logging.getLogger(__name__)

# 完整路径 = /api(网关) + /kb(服务) + /v1(本服务版本) + 具体端点
router = APIRouter(prefix="/kb/v1", tags=["knowledge"])


def _to_http(exc: KbError) -> HTTPException:
    return HTTPException(status_code=exc.code, detail=exc.message)


def get_kb_service(session: DBSession) -> KnowledgeService:
    return KnowledgeService(session)


def _basename(name: str) -> str:
    """取纯文件名，剥离任何目录成分(兼容 / 与 \\)，防路径注入。"""
    return PurePosixPath(name.replace("\\", "/")).name


async def _trigger_chunk_quiet(document_id: int) -> None:
    """上传后的自动摄取：只触发不等待，**失败不撤销上传**。

    文件已落盘、文档行已提交，那才是用户付了代价的部分；对端没起来只是“还没开始加”，
    文档停在 pending 等用户手动摄取即可。这里抛异常会把一次正常的上传报成 500。
    """
    try:
        await ingest_client.trigger_chunk(document_id)
    except ingest_client.IngestServiceError:
        logger.warning(
            "上传后自动摄取触发失败：doc=%s（文档停在待处理，可手动重新摄取）",
            document_id, exc_info=True,
        )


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
        # 嵌入模型/维度由服务层取当前选用端点固化，请求体不收模型字段
        kb = await service.create_kb(
            user=current_user,
            name=payload.name,
            description=payload.description,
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
    response_model=PageDocumentOut,
    summary="库内文档列表（分页：按创建时间倒序）",
)
async def list_documents(
    kb_id: int,
    session: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, Query(ge=1, description="页码，从 1 开始")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页条数")] = 20,
):
    service = get_kb_service(session)
    try:
        docs, total = await service.list_documents(
            user=current_user, kb_id=kb_id, page=page, page_size=page_size
        )
    except KbError as exc:
        raise _to_http(exc) from exc
    return PageDocumentOut(
        items=[DocumentOut.model_validate(d) for d in docs],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/bases/{kb_id}/documents/upload",
    response_model=DocumentOut,
    status_code=status.HTTP_202_ACCEPTED,
    summary="上传文档（multipart：流式落盘 + 建档；解析/切分/嵌入由摄取服务异步完成）",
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
    # 首次有文档入库：提交后请 vector 服务懒建 collection（尽力而为，失败不拖上传）
    background_tasks.add_task(ensure_collection_for_kb, kb_id)
    # immediate_index=True：上传受理后立即触发 chunk 服务（仍是后台、不等解析完）；
    # 拆分后本进程已不跑流水线，“返回即就绪”这个旧语义不再存在，只剩“返回即已受理”。
    # False：仅登记+落盘，由用户手动点摄取。
    if payload.immediate_index:
        background_tasks.add_task(_trigger_chunk_quiet, doc.id)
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


@router.get(
    "/chunks/{chunk_id}",
    response_model=ChunkOut,
    summary="引用来源正文详情",
)
async def get_chunk_detail(chunk_id: int, session: DBSession, user: OptionalUser):
    """对话里点开 [n] 取那段被引用的原文：走可选鉴权而不是 CurrentUser，因为游客的引用
    同样得能点开（只限公开库，判据见服务层 get_chunk）。"""
    service = get_kb_service(session)
    try:
        chunk = await service.get_chunk(user=user, chunk_id=chunk_id)
    except KbError as exc:
        raise _to_http(exc) from exc
    return ChunkOut.model_validate(chunk)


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
    summary="摄取文档（触发解析切分作业；返回复位后的快照）",
)
async def ingest_document(doc_id: int, session: DBSession, current_user: CurrentUser):
    """验归属 + 拒在途 + 复位 pending，然后**同步**触发 chunk 服务受理。

    为什么这一跳不放进 BackgroundTasks：对端受理是毫秒级的（只校验存在就回 202），
    而同步能把“chunk 服务根本没起来”当场告知用户——异步只能让用户对着停在
    pending 的文档干等。作业本身（解析、切分、向量化）仍在对端后台跑。

    触发失败时文档刻意留在 pending（不在在途集，用户可直接重试）而不是回滚成原状态：
    原状态可能是 ready，回滚会把“已受理但未知”伪装成“一切正常”。
    """
    service = get_kb_service(session)
    try:
        doc = await service.prepare_ingest(user=current_user, doc_id=doc_id)
    except KbError as exc:
        raise _to_http(exc) from exc
    try:
        await ingest_client.trigger_chunk(doc.id)
    except ingest_client.IngestServiceError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"摄取服务不可达，未开始处理：{exc}",
        ) from exc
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
