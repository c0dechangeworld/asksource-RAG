"""知识库业务层：权限校验、同名禁止、级联软删等规则集中于此。"""
from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from common.core.config import settings
from common.core.file_store import get_storage
from common.models.kb_chunk import KbChunk
from common.models.kb_document import DocStatus, KbDocument
from common.models.knowledge_base import KnowledgeBase
from common.models.user import User
from common.repositories.kb_repo import (
    KbChunkRepository,
    KbDocumentRepository,
    KnowledgeBaseRepository,
)
from common.repositories.base import DuplicateRecordError
# 在途状态集不在此自定义，由契约层统一持有（见 common/core/ingest_contract 的在途状态一节）：
# 拆服务后“谁在跑”不再等于“本进程在跑”，只有全集能挡住拒删/拒重摄。
from common.core.ingest_contract import IN_FLIGHT_STATUSES
from common.services.embedding_config_service import EmbeddingConfigService

logger = logging.getLogger(__name__)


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
    async def create_kb(self, *, user: User, name: str, description: str | None) -> KnowledgeBase:
        if await self.kbs.name_taken(user.id, name):
            raise KbError("已存在同名知识库", code=409)
        # 模型/维度不再由客户端选：建库时固化当前选用的嵌入端点（保存已校验、维度已实测）。
        # 配置域统一（2026-11）：provider 注册表退役，可同时只有一条端点在工作
        ep = await EmbeddingConfigService(self._session).get_active_endpoint()
        if ep is None:
            raise KbError(
                "未配置嵌入端点：请管理员在“设置 → AI 服务配置”登记并选用后再建库", code=400
            )
        kb = KnowledgeBase(
            name=name,
            description=description,
            owner_id=user.id,
            embedding_model=ep["model"],
            embedding_dim=ep["dim"],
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
        self,
        *,
        user: User,
        kb_id: int,
        name: str | None,
        description: str | None,
        visibility: str | None = None,
    ) -> KnowledgeBase:
        kb = await self._get_owned_kb(user, kb_id)
        if name is not None and name != kb.name:
            if await self.kbs.name_taken(user.id, name, exclude_id=kb.id):
                raise KbError("已存在同名知识库", code=409)
            kb.name = name
        if description is not None:
            kb.description = description
        # 枚举合法性已由 schema 层 validator 拦截，这里直接赋值；跨用户可见链路未打通前仅落字段
        if visibility is not None:
            kb.visibility = visibility
        self._touch(kb, user)
        try:
            await self.kbs.flush()
        except DuplicateRecordError as exc:
            raise KbError("已存在同名知识库", code=409) from exc
        await self._session.refresh(kb)
        return kb

    async def delete_kb(self, *, user: User, kb_id: int) -> None:
        """软删整库：库 → 文档 → 切片逐层标记 del_flag，并同步清理落盘的上传文件。"""
        kb = await self._get_owned_kb(user, kb_id)
        docs = await self.docs.list_by_kb(kb.id)
        if any(d.status in IN_FLIGHT_STATUSES for d in docs):
            raise KbError("库内存在处理中的文档，请待其完成后重试删除", code=409)
        # 文件 key 必须在软删前采集：list_by_kb 带 del_flag 过滤，删后就数不到了
        keys = [d.file_path for d in docs if d.file_path]
        await self.chunks.soft_delete_by_kb(kb.id)
        await self.docs.soft_delete_all(kb_id=kb.id)
        self._touch(kb, user)
        await self.kbs.soft_delete(kb)
        await self._remove_files(keys)

    # ==================== 文档 ====================
    async def list_documents(
        self, *, user: User, kb_id: int, page: int = 1, page_size: int = 20
    ) -> tuple[list[KbDocument], int]:
        """分页列表：返回 (当页行, 库内总数)，总数供前端算页数。"""
        await self._get_owned_kb(user, kb_id)
        rows = await self.docs.page_by_kb(kb_id, offset=(page - 1) * page_size, limit=page_size)
        return rows, await self.docs.count_by_kb(kb_id)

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

    async def get_chunk(self, *, user: User | None, chunk_id: int) -> KbChunk:
        """引用来源的正文详情：可见性判据与问答的检索口径对齐，而不是照抄文档详情那套。

        为什么是「public 或 owner」而不是复用 _get_owned_kb：对话链路里游客的检索范围就是
        list_public()（见 chat_service._guest_scope），公开库的内容本来就已经流给任何提问的
        人；这里若只认 owner，用户点开自己刚看到的引用反而会 404。反过来把 team 也放开则超出
        现状——跨用户可见链路未打通，team 对非 owner 既查不到也不该读得到。

        三种落空统一同一句 404：切片不存在（含已随文档删除）、库已删、既不是你的也未公开。
        不分开写是因为这个端点按 ID 取内容，detail 一区分就成了别人的库号/文档存在性探针。
        """
        chunk = await self.chunks.get_by_id(chunk_id)
        if chunk is None:
            raise KbError("引用来源不存在或无权访问", code=404)
        kb = await self.kbs.get_by_id(chunk.kb_id)
        if kb is None or (kb.visibility != "public" and (user is None or kb.owner_id != user.id)):
            raise KbError("引用来源不存在或无权访问", code=404)
        return chunk

    async def prepare_ingest(self, *, user: User, doc_id: int) -> KbDocument:
        """摄取端点入口：验归属 → 拒在途 → 复位 pending，返回快照供路由直出。

        真正的流水线在 chunk 服务（路由这里只做 HTTP 触发，见 routes/knowledge.py），
        此处只把文档推进到可作业起点；重复摄取靠"在途 409 + 作业内中间态互斥"双层防护。
        """
        doc = await self.get_document(user=user, doc_id=doc_id)
        if doc.status in IN_FLIGHT_STATUSES:
            raise KbError("文档正在处理中，请稍后再试", code=409)
        self._reset_processing(doc)
        self._touch(doc, user)
        await self.docs.flush()
        await self._session.refresh(doc)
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

    async def delete_document(self, *, user: User, doc_id: int) -> KbDocument:
        """软删文档（级联切片）+ 清上传文件；在途拒删，向量由路由后台任务异步清。"""
        doc = await self.get_document(user=user, doc_id=doc_id)
        if doc.status in IN_FLIGHT_STATUSES:
            raise KbError("文档正在处理中，请稍后再试", code=409)
        key = doc.file_path
        await self.chunks.soft_delete_by_document(doc.id)
        self._touch(doc, user)
        await self.docs.soft_delete(doc)
        await self._remove_files([key] if key else [])
        # 返回被删快照：路由据此投 delete_vectors_for_doc 后台任务（post-commit 清向量）
        return doc

    @staticmethod
    async def _remove_files(keys: list[str]) -> None:
        """软删后同步清理上传实体文件：尽力而为——DB 已提交软删，不因磁盘清理失败把接口报成 500；
        storage.delete 本身幂等（缺失静默），真 IO 异常留 warning 供人工/后续孤儿文件清理。"""
        if not keys:
            return
        storage = get_storage()
        for key in keys:
            try:
                await storage.delete(key)
            except Exception:  # noqa: BLE001 - 清理失败不回滚业务删除
                logger.warning("删除文档后清理上传文件失败（孤儿文件待处理）: %r", key, exc_info=True)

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
        # 与 error_message 同进同退：两个失败字段是一套，只清一个就会流出“有原因没阶段”这种半截现场
        doc.failed_step = None
        doc.chunk_count = 0

    @staticmethod
    def _touch(obj: object, user: User) -> None:
        """记录更新审计字段。"""
        obj.update_user_id = user.id  # type: ignore[attr-defined]
        obj.update_by = user.username  # type: ignore[attr-defined]
