"""知识库业务层：权限校验、同名禁止、级联软删等规则集中于此。"""
from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.file_store import get_storage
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


class _UploadTooLarge(Exception):
    """流式落盘累计字节超 upload_max_bytes：仅用于中断 save 并触发半成品清理，不外泄。"""


def _format_size_limit(n_bytes: int) -> str:
    """字节上限转人类可读：≥1MB 用 MB(非整除留一位小数)，否则用 KB。"""
    mb = n_bytes / (1024 * 1024)
    if mb >= 1:
        return f"{mb:.0f} MB" if abs(mb - round(mb)) < 0.05 else f"{mb:.1f} MB"
    return f"{n_bytes / 1024:.0f} KB"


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

    async def upload_document(
        self,
        *,
        user: User,
        kb_id: int,
        name: str,
        file_type: str,
        chunks: AsyncIterator[bytes],
    ) -> KbDocument:
        """上传文档：流式落盘(顺带累计 size / 计算 sha256) + 登记 kb_documents 行(status=pending)。

        库内禁止同名；key 服务端生成(kb/{kb_id}/{uuid}/{name})，写入与登记同处一个流程。
        解析/切分/嵌入入库流水线由后续步骤推进，本方只到“落盘+建档”。
        """
        await self._get_owned_kb(user, kb_id)

        if await self.docs.get_by_kb_and_name(kb_id, name) is not None:
            raise KbError("库内已存在同名文档，请重命名或删除后重新上传", code=409)

        storage = get_storage()
        key = f"kb/{kb_id}/{uuid.uuid4().hex}/{name}"
        max_bytes = settings.upload_max_bytes
        digest = hashlib.sha256()
        size = 0

        async def _counting():
            nonlocal size
            async for chunk in chunks:
                if not chunk:
                    continue
                size += len(chunk)
                if max_bytes and size > max_bytes:
                    raise _UploadTooLarge
                digest.update(chunk)
                yield chunk

        try:
            await storage.save(key, _counting())
        except _UploadTooLarge:
            # save 内部已 unlink 半成品；此处 delete 幂等兼做跨后端保险
            await storage.delete(key)
            raise KbError(f"文件超过大小上限（{_format_size_limit(max_bytes)}）", code=413)
        except Exception as exc:  # noqa: BLE001 - 落盘失败清理半成品并向用户报错
            await storage.delete(key)
            raise KbError("文件存储失败", code=500) from exc

        doc = KbDocument(
            kb_id=kb_id,
            name=name,
            file_type=file_type,
            file_size=size,
            file_hash=digest.hexdigest(),
            file_path=key,
            create_user_id=user.id,
            create_by=user.username,
        )
        self._reset_processing(doc)
        try:
            return await self.docs.create(doc)
        except DuplicateRecordError as exc:
            # 并发同名：唯一索引兜底；删掉刚落的孤儿文件避免脏存
            await storage.delete(key)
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
