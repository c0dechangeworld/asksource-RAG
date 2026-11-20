"""消息(message)表模型：会话内的一轮 user / assistant 发言。

职责边界：
- **正文只有文本**。上下文块、来源编号都在 assistant 行生成时定好，`content` 即送给用户
  的那段话；`citations` 单独存来源快照，是为了回看时不必从正文反向解析 `[n]`——用户能
  改标题、快照不能改，历史必须逐字可复现。
- `seq` 是会话内单调序号，配合 `(conversation_id, seq)` 唯一约束把"并发写同一条会话"
  的裁决下沉到 DB；读上下文按 seq 升序取尾部窗口，不依赖 create_time（同秒并发不可区分）。
- `status` 而非"要么成功要么没这行"：流式生成中途断开时，已产出的 token 已经付过钱，
  丢掉等于白烧——落一行 `interrupted`/`failed` 保留部分正文，与摄取侧"消费即落"同源。
- `reasoning` 单独一列而不是拼进 `content`：思维链不是给用户读的答案，混进正文就再也分不
  开哪些话该送给下一轮上下文、哪些话只是模型当时的草稿。
- `elapsed_ms` 量的是**整轮**（请求进路由 → 收尾），不是模型那一跳：用户问的"这次花了多久"
  包含检索与重试退避。failed / interrupted 行也得带：那一轮确实把时间花掉了，而"慢在哪"
  往往正是失败轮次需要回答的问题。NULL = 这个列上线前的历史行。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import BigInteger, ForeignKey, Integer, JSON, String, UniqueConstraint
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column, relationship

from common.db.base import AuditMixin, Base, PrimaryKeyMixin, TimestampMixin

# 消息状态：ok=正常完成；failed=调用侧报错（含检索/LLM 异常）；interrupted=客户端断开
MESSAGE_STATUSES: tuple[str, ...] = ("ok", "failed", "interrupted")


class Message(Base, PrimaryKeyMixin, TimestampMixin, AuditMixin):
    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("conversation_id", "seq"),)

    conversation_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("conversations.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
        comment="所属会话",
    )

    role: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="角色：user / assistant"
    )
    content: Mapped[str] = mapped_column(MEDIUMTEXT, nullable=False, comment="消息正文")
    # 思维链（上游 delta.reasoning_content）逐帧原样留存：它是"可折叠思考区"的数据源，
    # 不落库就只能在生成的那一段里看一眼，刷新/回看就没了。
    # 只在 assistant 行且端点是思考型模型时非空；**不得参与上行的上下文**——把上一轮的
    # 内心独白再喂一遍既烧 token 又让模型把自己的旧推断当依据。
    reasoning: Mapped[str | None] = mapped_column(
        MEDIUMTEXT, nullable=True,
        comment="思维链原文（仅 assistant 行且思考型模型；不进上行的上下文）",
    )
    seq: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="会话内序号，从 1 开始（上下文窗口与排序依据）"
    )

    # assistant 行的来源快照：[{index, chunk_id, document_id, kb_id, doc_name, section_path, page, score}]
    # user 行恒为 NULL——引用只在答方产生，问句没有来源。
    citations: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True, comment="来源快照（仅 assistant 行；回看时逐字复现引用）"
    )
    status: Mapped[str] = mapped_column(
        String(16), server_default="ok", nullable=False,
        comment="产出状态：ok / failed / interrupted（后两者仍保留已产出的部分正文）",
    )
    model_name: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="产出该回答的模型名（审计留痕，user 行为 NULL）"
    )
    # 用单调时钟算出差值再落毫秒整数，而不是落两个 DATETIME：列只回答一个问题
    # ——"这轮多久"，存起止时间反而引入两个时钟的对齐问题（与 create_time 时区同类的坑）
    elapsed_ms: Mapped[int | None] = mapped_column(
        Integer, nullable=True,
        comment="本轮整段耗时（毫秒，请求进路由到收尾；NULL=未记录）",
    )

    conversation: Mapped["Conversation"] = relationship(back_populates="messages")  # noqa: F821

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Message id={self.id} conversation_id={self.conversation_id} seq={self.seq} role={self.role}>"
