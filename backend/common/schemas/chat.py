"""问答与会话的请求/响应模型。

双轨语义在这里就分好道（路由据 current_user 是否为 None 选分支）：
- 登录：`conversation_id` 定位历史，`messages` 一律忽略——上下文以库内为准，
  不让前端伪造历史去影响生成（那等于把 system prompt 的约束绕了一半）；
- 游客：必须回传 `messages`（前端 localStorage 的最近若干条），`conversation_id`
  禁止出现，否则就是拿别人的会话号读别人的历史。
"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from common.core.config import settings

CHAT_ROLES: tuple[str, ...] = ("user", "assistant")

# 单次请求显式指定的库数上限：并行召回是每库一跳 HTTP（含一次 query 嵌入），
# 不设顶就是一个请求打出几百路并发，把 vector 服务和嵌入配额一起打穿。
# 缺省（不传）走服务端解析的"名下全部库/全部公开库"，不受本值约束——那条路径
# 的量由用户自己建了多少库决定，是产品事实而非输入面，不该在这个字段上拦。
MAX_KB_IDS = 100


class ChatMessageIn(BaseModel):
    """游客上行的历史消息：只带角色与文本，不带引用（引用是服务端的产物，
    回传它既没意义也给伪造留门）。"""

    role: str = Field(..., examples=["user"])
    content: str = Field(..., min_length=1, max_length=settings.chat_max_input_chars)

    @field_validator("role")
    @classmethod
    def _check_role(cls, v: str) -> str:
        if v not in CHAT_ROLES:
            raise ValueError(f"不支持的角色，可选：{', '.join(CHAT_ROLES)}")
        return v


class ChatRequest(BaseModel):
    content: str = Field(
        ..., min_length=1, max_length=settings.chat_max_input_chars, description="本轮用户输入"
    )
    conversation_id: int | None = Field(
        default=None, ge=1, description="续问的会话；省略=新开一轮（仅登录态）"
    )
    kb_ids: list[int] | None = Field(
        default=None,
        max_length=MAX_KB_IDS,
        description="检索范围；省略=名下全部库（登录）/ 全部公开库（游客）",
    )
    messages: list[ChatMessageIn] = Field(
        default_factory=list,
        max_length=settings.chat_guest_max_messages,
        description="游客上行的最近历史（登录态忽略此字段，以库内历史为准）",
    )
    stream: bool = Field(default=True, description="true=SSE 流式；false=一次性 JSON")
    # 深度思考（上游请求体的 enable_thinking 同名同义）。**必须显式发 false 才关得掉**：
    # 实测当前选用端点（硅基流动 XingChenAGI/Xing4.0-29B）不带这个字段时默认就在思考
    # （reasoning_content 265 字），所以服务层是无条件带值而不是按真假省略
    enable_thinking: bool = Field(
        default=False, description="是否开启深度思考；默认关闭（关闭时不透传也不落库思维链）"
    )

    @field_validator("kb_ids")
    @classmethod
    def _check_kb_ids(cls, v: list[int] | None) -> list[int] | None:
        if v is not None and any(x <= 0 for x in v):
            raise ValueError("kb_ids 必须是正整数")
        return v


class ConversationUpdate(BaseModel):
    """会话当前仅开放重命名。"""

    title: str = Field(..., min_length=1, max_length=255)


class CitationOut(BaseModel):
    """一条引用：编号与正文里的 [n] 对应，定位信息供前端渲染来源条。"""

    index: int
    chunk_id: int
    document_id: int
    kb_id: int
    doc_name: str
    section_path: str | None = None
    page_start: int | None = None
    page_end: int | None = None
    score: float


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    role: str
    content: str
    # 思维链原文：只有 assistant 行且思考型模型才非空，其余一律 None（前端据此决定
    # 要不要渲染那个可折叠思考区，不必自己判空串）
    reasoning: str | None = None
    # 本轮整段耗时（毫秒）：NULL = 这个列上线前的历史行，前端据此不渲染那一行而不是报 0ms
    elapsed_ms: int | None = None
    seq: int
    citations: list[dict] | None = None
    status: str
    model_name: str | None = None
    create_time: datetime


class ConversationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    kb_ids: list[int] | None = None
    message_count: int
    last_message_at: datetime
    create_time: datetime


class PageConversationOut(BaseModel):
    """会话分页信封：侧栏"加载更多"与 /history 表格都需要 total。"""

    items: list[ConversationOut]
    total: int
    page: int
    page_size: int


class ChatResponse(BaseModel):
    """stream=false 的一次性应答（流式模式走 SSE，收尾事件与此同构）。"""

    conversation_id: int | None = None
    message_id: int | None = None
    answer: str
    citations: list[CitationOut] = Field(default_factory=list)
    # 本轮降级说明（未选库/检索失败/无命中）：与流式 meta 帧同名字段。它是用户知道
    # "这一轮没有库内依据"的唯一渠道——降级后答案看起来与平时一模一样
    notices: list[str] = Field(default_factory=list)
    # 思维链全文：非流式没有逐帧可发，一次性给完（空串 = 本轮没有思考内容）
    reasoning: str = ""
    # 整段耗时：与流式的 done 帧同名同口径（请求进路由 → 收尾）
    elapsed_ms: int = 0
