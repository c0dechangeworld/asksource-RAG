"""知识库业务层：权限校验、同名禁止、级联软删等规则集中于此。"""
from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.kb_document import DocStatus, KbDocument
from app.models.knowledge_base import KnowledgeBase
from app.models.user import User
from app.repositories.kb_repo import (
    KbChunkRepository,
    KbDocumentRepository,
    KnowledgeBaseRepository,
)
from app.repositories.base import DuplicateRecordError
from app.schemas.knowledge import ALLOWED_EMBEDDING_MODELS


class KbError(Exception):
    """知识库业务错误，与 AuthError 同构（routes 层转 HTTPException）。"""

    def __init__(self, message: str, code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class KnowledgeService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self.kbs = KnowledgeBaseRepository(session)
        self.docs = KbDocumentRepository(session)
        self.chunks = KbChunkRepository(session)

    # ==================== 知识库 ====================
    async def create_kb(self, *, user: User, name: str, description: str | None, embedding_model: str) -> KnowledgeBase:
        if await self.kbs.name_taken(user.id, name):
            raise KbError("已存在同名知识库", code=409)
        kb = KnowledgeBase(
            name=name,
            description=description,
            owner_id=user.id,
            embedding_model=embedding_model,
            embedding_dim=ALLOWED_EMBEDDING_MODELS[embedding_model],
            # 用户登录态操作：审计字段记录真实操作人
            create_user_id=user.id,
            create_by=user.username,
        )
        try:
            return await self.kbs.create(kb)
        except DuplicateRecordError as exc:
            # 前置 name_taken 只是友好拦截；真正的并发互斥由 DB 唯一索引裁决
            raise KbError("已存在同名知识库", code=409) from exc

    async def list_kbs(self, *, user: User) -> list[KnowledgeBase]:
        return await self.kbs.list_by_owner(user.id)

    async def get_kb(self, *, user: User, kb_id: int) -> KnowledgeBase:
        return await self._get_owned_kb(user, kb_id)

    async def update_kb(
        self, *, user: User, kb_id: int, name: str | None, description: str | None
    ) -> KnowledgeBase:
        kb = await self._get_owned_kb(user, kb_id)
        if name is not None and name != kb.name:
            if await self.kbs.name_taken(user.id, name, exclude_id=kb.id):
                raise KbError("已存在同名知识库", code=409)
            kb.name = name
        if description is not None:
            kb.description = description
        self._touch(kb, user)
        try:
            await self.kbs.flush()
        except DuplicateRecordError as exc:
            raise KbError("已存在同名知识库", code=409) from exc
        await self._session.refresh(kb)
        return kb

    async def delete_kb(self, *, user: User, kb_id: int) -> None:
        """软删整库：库 → 文档 → 切片逐层标记 del_flag。"""
        kb = await self._get_owned_kb(user, kb_id)
        await self.chunks.soft_delete_by_kb(kb.id)
        await self.docs.soft_delete_all(kb_id=kb.id)
        self._touch(kb, user)
        await self.kbs.soft_delete(kb)

    # ==================== 文档 ====================
    async def list_documents(self, *, user: User, kb_id: int) -> list[KbDocument]:
        await self._get_owned_kb(user, kb_id)
        return await self.docs.list_by_kb(kb_id)

    async def register_document(
        self,
        *,
        user: User,
        kb_id: int,
        name: str,
        file_type: str,
        file_size: int,
        file_hash: str,
    ) -> KbDocument:
        """文档登记：库内禁止同名。已存在同名则拒绝，由用户自行更名或删除后重传。
        真实文件流水线（步骤 3）接入后由上传接口复用本方法。"""
        await self._get_owned_kb(user, kb_id)

        if await self.docs.get_by_kb_and_name(kb_id, name) is not None:
            raise KbError("库内已存在同名文档，请重命名或删除后重新上传", code=409)

        doc = KbDocument(
            kb_id=kb_id,
            name=name,
            file_type=file_type,
            file_size=file_size,
            file_hash=file_hash,
            # 存储 key 由服务端生成，防客户端路径注入；文件实体在步骤 3 上传接口落位
            file_path=f"kb/{kb_id}/{uuid.uuid4().hex}/{name}",
            create_user_id=user.id,
            create_by=user.username,
        )
        self._reset_processing(doc)
        try:
            return await self.docs.create(doc)
        except DuplicateRecordError as exc:
            # 并发下另一请求刚插入同名文档：唯一索引兜底，统一按重名拒绝
            raise KbError("库内已存在同名文档，请重命名或删除后重新上传", code=409) from exc

    async def get_document(self, *, user: User, doc_id: int) -> KbDocument:
        doc = await self.docs.get_by_id(doc_id)
        if doc is None:
            raise KbError("文档不存在", code=404)
        await self._get_owned_kb(user, doc.kb_id)
        return doc

    async def rename_document(self, *, user: User, doc_id: int, name: str) -> KbDocument:
        doc = await self.get_document(user=user, doc_id=doc_id)
        if name != doc.name and await self.docs.get_by_kb_and_name(doc.kb_id, name) is not None:
            raise KbError("库内已存在同名文档", code=409)
        doc.name = name
        self._touch(doc, user)
        try:
            await self.docs.flush()
        except DuplicateRecordError as exc:
            raise KbError("库内已存在同名文档", code=409) from exc
        await self._session.refresh(doc)
        return doc

    async def delete_document(self, *, user: User, doc_id: int) -> None:
        doc = await self.get_document(user=user, doc_id=doc_id)
        await self.chunks.soft_delete_by_document(doc.id)
        self._touch(doc, user)
        await self.docs.soft_delete(doc)

    # ==================== 内部 ====================
    async def _get_owned_kb(self, user: User, kb_id: int) -> KnowledgeBase:
        """不存在与非本人统一 404，避免库 ID 探测（信息泄露最小化）。"""
        kb = await self.kbs.get_by_id(kb_id)
        if kb is None or kb.owner_id != user.id:
            raise KbError("知识库不存在", code=404)
        return kb

    @staticmethod
    def _reset_processing(doc: KbDocument) -> None:
        """登记时置处理流水线起点。"""
        doc.status = DocStatus.PENDING
        doc.error_message = None
        doc.chunk_count = 0

    @staticmethod
    def _touch(obj: object, user: User) -> None:
        """记录更新审计字段。"""
        obj.update_user_id = user.id  # type: ignore[attr-defined]
        obj.update_by = user.username  # type: ignore[attr-defined]
