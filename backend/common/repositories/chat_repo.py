"""会话与消息的数据访问层。查询一律走基类的 del_flag 过滤规则。

编排层（chat_service）只通过这里读历史，不自己写 select——`base_select()` 是软删除
全局过滤的唯一入口，绕过它就等于给未来的删会话留下"幽灵消息还在上下文里"的坑。
"""
from __future__ import annotations

from sqlalchemy import func, select, update

from common.models.conversation import Conversation
from common.models.message import Message
from common.repositories.base import BaseRepository


class ConversationRepository(BaseRepository):
    model = Conversation

    async def list_by_user(
        self, user_id: int, *, offset: int = 0, limit: int = 20, q: str | None = None
    ) -> list[Conversation]:
        """会话列表：主序 last_message_at 倒序，同值时补 id 次级序保证全序
        （否则 offset 分页跨页会重漏，与 kb_documents 分页同源问题）。"""
        stmt = self.base_select().where(Conversation.user_id == user_id)
        if q:
            stmt = stmt.where(Conversation.title.like(f"%{q}%"))
        stmt = stmt.order_by(Conversation.last_message_at.desc(), Conversation.id.desc())
        return list((await self._session.execute(stmt.offset(offset).limit(limit))).scalars().all())

    async def count_by_user(self, user_id: int, *, q: str | None = None) -> int:
        stmt = (
            select(func.count())
            .select_from(Conversation)
            .where(Conversation.user_id == user_id, Conversation.del_flag == 0)
        )
        if q:
            stmt = stmt.where(Conversation.title.like(f"%{q}%"))
        return int((await self._session.execute(stmt)).one()[0])

    async def touch(
        self,
        conversation_id: int,
        *,
        title: str | None = None,
        bump_count: int = 0,
    ) -> None:
        """刷新会话活跃态：一轮问答收尾时 `bump_count=2`（user+assistant）+ 当前时间。

        走 UPDATE 而非"读对象→改属性→flush"：收尾发生在流式之后，此时早先载的 ORM
        对象可能已被别处刷新过，直接语句更新既省一次 SELECT 也避开脏对象回写。
        重命名（只给 title）不动 last_message_at，否则改标题会把旧会话顶到列表最前。

        时间用 `func.now()` 而不是 Python 的 `datetime.now(...)`：本表 create_time 是 MySQL
        NOW() 按会话时区（database.py 里钉死的 +08:00）产出的，前端把两个裸 DATETIME 都
        当本地时间直接展示。应用进程时区却不必是 +08:00（容器默认 UTC），自己拼一个“今天
        ”就会与“创建于”差八个小时——同一个表的两个时间列必须用同一个时钟。
        """
        values: dict[str, object] = {}
        if title is not None:
            values["title"] = title
        if bump_count:
            values["last_message_at"] = func.now()
            values["message_count"] = Conversation.message_count + bump_count
        if not values:
            return
        await self._session.execute(
            update(Conversation).where(Conversation.id == conversation_id).values(**values)
        )
        await self._session.flush()


class MessageRepository(BaseRepository):
    model = Message

    async def list_by_conversation(
        self, conversation_id: int, *, limit: int | None = None
    ) -> list[Message]:
        """按 seq 升序取会话内消息；给了 limit 就只取**尾部** limit 条（上下文窗口）。

        取尾部必须"倒序取 N 再翻转"，不能正序 limit N——正序拿到的是最早那几轮，
        而多轮上下文要的是最近的。
        """
        stmt = self.base_select().where(Message.conversation_id == conversation_id)
        if limit is not None:
            rows = (
                await self._session.execute(
                    stmt.order_by(Message.seq.desc()).limit(limit)
                )
            ).scalars().all()
            return list(reversed(rows))
        return list((await self._session.execute(stmt.order_by(Message.seq))).scalars().all())

    async def next_seq(self, conversation_id: int) -> int:
        """会话内下一个序号：max(seq)+1，空会话为 1。

        不用 count()+1：软删过消息时 count 会小于 max(seq)，接着写就撞唯一约束。
        """
        stmt = (
            select(func.max(Message.seq))
            .where(Message.conversation_id == conversation_id, Message.del_flag == 0)
        )
        current = (await self._session.execute(stmt)).scalar_one_or_none()
        return int(current) + 1 if current is not None else 1
