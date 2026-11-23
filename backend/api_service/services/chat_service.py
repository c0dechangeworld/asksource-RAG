"""问答编排服务（api 服务）：定范围 → 多库并行召回 → 跨库加权融合 → 装配 → 生成 → 落库。

为什么放在 api 服务而不是新起第四个进程：这一层的三种依赖（MySQL 历史、vector 的 HTTP
召回、LLM 端点配置）api 全都已经有通路，再起一个服务只是多一套部署与密钥注入。

三条主线的设计理由：
1. **双轨**：登录态有状态（会话与消息落库，多轮上下文从 messages 读，前端伪造不了）；
   游客态无状态（上下文由前端从 localStorage 回传，服务端一行不写，也不留 citations 快照）。
2. **两次融合各管一件事**：库内的 dense+BM25 由 Milvus RRFRanker 合成一个 score
   （vector 服务负责，见 vector_service/vector_store.hybrid_search）；这里做的是
   **跨库**合并——不同 collection 的 score 量级不可比（同一句 query 在 A 库拿 0.03、
   在 B 库拿 0.017 完全可能），所以先在库内 min-max 归一再按权重合成。
   其上还有一层可选的 rerank 精排（配置了 rerank 端点才生效）：前两次排序解决"谁进候选"，
   精排解决"候选里谁真正回答问题"——它要正文，所以只能站在取完正文之后；
   任何失败回退融合序并随 notices 说明，未配置则整层跳过（行为与历史逐字一致）。
3. **生成中途不丢账**：用户消息在流式开始前就提交；助手消息由 finalize 落在**独立会话**
   里，正常/失败/断开三条路都各落一行（status=ok/failed/interrupted）——已经付过钱的
   token 不该因为一次断连凭空消失，与摄取侧"消费即落"同源。
4. **降级与失败都要说得出原因**：检索那一步失败不拦生成，但原因必须跟着答案走（notices）；
   模型瞬时故障在**一个 token 都还没出**时重试退避，进度实时推给前端（status 条目）；
   一条正文都没有时抛诊断而不是静默收尾。能对上的只有这一层——日志与默认值都不会
   出现在用户眼前。
5. **思维链不丢也不混进正文**：思考型模型在正文之前可以沉默十几秒到几十秒，上游这段时间
   逐帧吐 `delta.reasoning_content`。旧实现把它压成空串只当"在想"的信号，用户盯着一片
   空白；现在原样流出去（reasoning 条目）并随正文一同落库，前端负责渲染可折叠思考区。
6. **深度思考是个开关而不是模型属性**：`enable_thinking` 逐轮从请求进来、无条件传给上游
   （实测不发这个字段时上游默认就在思考，所以"默认关闭"只能靠显式发 false）。关掉时
   后端把上游仍吐来的 reasoning 条目直接丢掉——不透传也不落库，开关就得真能关掉。
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import httpx
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.services.llm_config_service import LlmConfigService
from api_service.services.rerank_config_service import RerankConfigService, _rerank_url
from common.core import ingest_client
from common.core.config import settings
from common.core.database import AsyncSessionLocal
from common.core.openai_urls import chat_url
from common.models.kb_document import KbDocument
from common.models.message import Message
from common.models.user import User
from common.repositories.chat_repo import ConversationRepository, MessageRepository
from common.repositories.kb_repo import (
    KbChunkRepository,
    KbDocumentRepository,
    KnowledgeBaseRepository,
)
from common.models.conversation import Conversation

logger = logging.getLogger(__name__)

# LLM 流式调用的超时：两帧之间的间隔算 read，冷启动的第一帧可能等上几十秒
# （VLM 实测过 ~50s），read 给小了会在答案刚要开始时误杀，connect 不必跟着放大。
LLM_CONNECT_TIMEOUT = 10.0
LLM_READ_TIMEOUT = 120.0

# 会话标题取首轮问题的长度：再长就把列表挤成两行，而截断的信息损失可以忽略
TITLE_MAX_CHARS = 24

SYSTEM_BASE = (
    "你是知识库问答助手。请严格依据下面的【资料】作答，并在引用了某条资料的句子末尾"
    "标注其编号，形如 [1] 或 [1][3]；【资料】里没有答案时直说查不到，不要编造。"
    "回答用简体中文，直接给结论，不复述问题。"
)
SYSTEM_NO_CONTEXT = (
    "本轮没有检索到任何资料（知识库未命中或向量检索不可用）。若问题需要知识库依据，"
    "请如实说明查不到；不需要知识库依据的通用问题可以正常回答。"
)


class ChatError(Exception):
    """问答业务错误（routes 层转 HTTPException / SSE error 事件）。与 KbError 同构。"""

    def __init__(self, message: str, code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class LlmUpstreamError(RuntimeError):
    """上游返回非 2xx（带状态码与可选的 Retry-After，供重试判据使用）。

    与 ChatError 分开：那是给用户的最终口径，而这一层是"还要不要再来一轮"判断用的现场。
    """

    def __init__(
        self, message: str, *, status_code: int = 0, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after


# 可重试的上游状态码：429=限流（短暂等待可恢复，常伴 Retry-After）；500/502/503/504=上游
# 或其网关瞬时故障。与 vector_service/embedding.py 的 _RETRYABLE_STATUS 同判据（那边是按实测结果定下来的表），
# 但刻意各留一份：嵌入侧还连着在飞闸门与批量配额，两边调度的不是同一个东西，抽成
# 一个常量等于把两个服务的退避策略绑在一处改动上。
# 401/403 不进表：密钥错重试只会把十几秒的"重试中"糊在一个永远不通的配置上。
# （参考实现将 401 当瞬时故障，因为它同时拿住了跨模型降级；本轮未取降级链，不能这么干）
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


@dataclass
class Candidate:
    """一条召回候选（跨库融合后的形态）：只带定位信息与最终分。"""

    chunk_id: int
    document_id: int
    kb_id: int
    score: float


@dataclass
class ContextChunk:
    """一条真正进入上下文的切片（正文已从 MySQL 取到、元数据齐全）。"""

    chunk_id: int
    document_id: int
    kb_id: int
    doc_name: str
    content: str
    section_path: str | None
    page_start: int | None
    page_end: int | None
    score: float

    def citation(self, index: int) -> dict[str, Any]:
        """引用快照：编号与正文里的 [n] 对应，落库与下发共用同一份形状。"""
        return {
            "index": index,
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "kb_id": self.kb_id,
            "doc_name": self.doc_name,
            "section_path": self.section_path,
            "page_start": self.page_start,
            "page_end": self.page_end,
            "score": round(self.score, 6),
        }


@dataclass
class Turn:
    """一轮问答的现场。

    prepare 产出它 → stream_turn 消费它（边收边往 buffer 追加）→ finalize 依据它收尾。
    **Turn 存在即意味着 user 行已提交**（登录态），所以收尾时消息数一律 +2；游客态
    两个 id 都是 None，finalize 直接空转。
    """

    is_guest: bool
    conversation_id: int | None
    title: str | None
    user_id: int | None
    user_name: str | None
    model_name: str | None
    messages: list[dict[str, str]]
    citations: list[dict[str, Any]]
    llm: dict[str, Any]
    # 本轮的降级说明（未选库/检索失败/无命中）：随 meta 帧下发。刻意不落库：它是
    # "这一轮怎么来的"过程信息，回看不需要它，加一列的代价是每次改口径都要跑迁移
    notices: list[str] = field(default_factory=list)
    buffer: list[str] = field(default_factory=list)
    # 思维链片段：与 buffer 同命——边收边攒，中断/失败时已产出的那部分照样落库；
    # 但它**不参与上行上下文**（历史只读 content 列），那是模型当时的草稿，不是结论
    reasoning: list[str] = field(default_factory=list)
    # 本轮是否开了深度思考：同时决定上游请求体里的 enable_thinking 与要不要收下它吐的草稿
    enable_thinking: bool = False
    finalized: bool = False

    @property
    def partial_text(self) -> str:
        return "".join(self.buffer)

    @property
    def partial_reasoning(self) -> str:
        return "".join(self.reasoning)


def fuse_candidates(
    per_kb_hits: Iterable[tuple[int, Sequence[Mapping[str, Any]]]],
    *,
    score_weight: float | None = None,
    rrf_weight: float | None = None,
    rrf_k: int | None = None,
    top_k: int | None = None,
) -> list[Candidate]:
    """跨库加权融合：`final = score_weight * 库内归一分 + rrf_weight * 名次 RRF 分`。

    为什么不直接把各库 score 拼起来排序：跨 collection 不可比（见模块注释）。归一化又把
    "库内第 1 名"和"库里勉强排上号"压成了同一个量级起点，所以再加一项名次分——它跨库
    可比（第 1 名就是第 1 名），两项互补才是这次融合的意义。

    单条结果（或全等分数使 max==min）时归一分统一记 1.0：除以 0 不可用，而"该库唯一
    的候选就是它最好的候选"是事实陈述，不是猜。

    chunk_id 全局唯一且一个 chunk 只属一个库 → 跨库天然不重复，无需去重。
    """
    sw = settings.fusion_score_weight if score_weight is None else score_weight
    rw = settings.fusion_rrf_weight if rrf_weight is None else rrf_weight
    k = settings.retrieval_rrf_k if rrf_k is None else rrf_k
    limit = settings.retrieval_top_k if top_k is None else top_k

    merged: list[Candidate] = []
    for kb_id, hits in per_kb_hits:
        if not hits:
            continue
        scores = [float(h.get("score") or 0.0) for h in hits]
        lo, hi = min(scores), max(scores)
        span = hi - lo
        for rank, (hit, raw) in enumerate(zip(hits, scores), start=1):
            norm = 1.0 if span <= 0 else (raw - lo) / span
            rrf = 1.0 / (k + rank)
            try:
                chunk_id = int(hit["chunk_id"])
                document_id = int(hit["document_id"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ChatError(f"召回响应缺少 chunk_id/document_id：{exc}", 502) from exc
            merged.append(
                Candidate(
                    chunk_id=chunk_id,
                    document_id=document_id,
                    kb_id=kb_id,
                    score=sw * norm + rw * rrf,
                )
            )
    # 次级键固定为 chunk_id：同分时排序结果不随 dict 迭代顺序飘，测试与分页都才有确定答案
    merged.sort(key=lambda c: (-c.score, c.chunk_id))
    return merged[:limit]


def _rerank_order(body: Mapping[str, Any], n: int) -> list[tuple[int, float]]:
    """校验 rerank 响应形状并摊成 (原下标, 相关度分)；任何不对都抛 ValueError 给回退。

    条数与 index 范围都要钉：上游少给一条就意味着有一个候选的位次没被说过，
    拿残缺的次序当最终次序是比回退更糟的错。越界/缺失/非数值都由这里的显式
    转换报出来，而不是在装配处拿 KeyError/TypeError 碰运气。
    """
    results = body.get("results")
    if not isinstance(results, list):
        raise ValueError("响应缺少 results 数组")
    out: list[tuple[int, float]] = []
    for item in results:
        if not isinstance(item, Mapping):
            raise ValueError(f"results 元素不是对象：{item!r:.120}")
        try:
            idx = int(item["index"])
            score = float(item["relevance_score"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"results 元素缺 index/relevance_score：{exc}") from exc
        if not 0 <= idx < n:
            raise ValueError(f"index 越界：{idx}（候选 {n} 条）")
        out.append((idx, score))
    if len(out) != n:
        raise ValueError(f"返回 {len(out)} 条，期望 {n} 条")
    return out


def _page_label(start: int | None, end: int | None) -> str:
    if start is None:
        return ""
    if end is None or end == start:
        return f"｜页：{start}"
    return f"｜页：{start}-{end}"


def build_context_block(chunks: Sequence[ContextChunk]) -> str:
    """编号资料块：`[n] 文档｜章节｜页` + 正文，与 citation(index) 一一对应。"""
    parts = []
    for i, c in enumerate(chunks, start=1):
        head = f"[{i}] 文档：{c.doc_name}"
        if c.section_path:
            head += f"｜章节：{c.section_path}"
        head += _page_label(c.page_start, c.page_end)
        parts.append(f"{head}\n{c.content}")
    return "\n\n".join(parts)


def build_llm_messages(
    *, question: str, history: Sequence[tuple[str, str]], chunks: Sequence[ContextChunk]
) -> list[dict[str, str]]:
    """system(指令+资料) → 历史 → 本轮问题。

    资料放 system 而不是拼进最后一句用户话里：历史里已经有多条用户消息，把资料挂在
    末尾会让模型分不清"哪些话是依据、哪些是用户说的"，编号引用也更容易串位。
    """
    if chunks:
        system = f"{SYSTEM_BASE}\n\n【资料】\n{build_context_block(chunks)}"
    else:
        system = f"{SYSTEM_BASE}\n{SYSTEM_NO_CONTEXT}"
    return [
        {"role": "system", "content": system},
        # 历史在两边都是 (role, content) 二元组（库里按行取、游客按上行转），进 prompt 才拼成消息体
        *[{"role": role, "content": text} for role, text in history],
        {"role": "user", "content": question},
    ]


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    """只取数值形 Retry-After（HTTP-date 形态不解析，宁可退回默认退避也不去猜时间）。"""
    raw = resp.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _retry_delay(attempt: int, exc: Exception) -> float | None:
    """这一次失败值不值得等一轮再来；不值得（确定性错误）返回 None。

    429 带上游明说的 Retry-After 就听它的（封顶 llm_retry_max_delay，防上游用大值把
    这一轮挂死），其余瞬时错误走指数退避 base*2^(n-1)。与嵌入层同一判据，只是不做
    jitter：这里是一个人在前台等一次回答，那边是成千上万批在后台排队防同步重试峰。
    """
    retry_after: float | None = None
    if isinstance(exc, LlmUpstreamError):
        if exc.status_code not in _RETRYABLE_STATUS:
            return None
        retry_after = exc.retry_after
    elif not isinstance(exc, httpx.TransportError):
        return None
    if retry_after is not None:
        return min(retry_after, settings.llm_retry_max_delay)
    return min(settings.llm_retry_base_delay * 2 ** (attempt - 1), settings.llm_retry_max_delay)


def _llm_failure_message(exc: Exception, attempt: int) -> str:
    """重试也救不回来时的最终口径：把"重试过"与"根本没重试"分开说。"""
    retried = f"（已重试 {attempt - 1} 次仍不可用）" if attempt > 1 else ""
    if isinstance(exc, LlmUpstreamError):
        return f"{exc.message}{retried}"
    return f"调用模型失败{retried}：{type(exc).__name__}: {str(exc)[:200]}"


def _empty_answer_hint(finish_reason: str) -> str:
    """一条正文都没收到时的诊断：finish_reason 是唯一能从上游拿到的线索。"""
    if finish_reason == "length":
        return (
            "模型未产出任何正文：生成长度上限被占满，思考型模型的思维链常在这里吃掉整个预算。"
            "请改用非思考模型，或在端点侧调大生成上限。"
        )
    if finish_reason == "content_filter":
        return "模型未产出任何正文：回答被上游的内容安全策略拦截。"
    return (
        "模型未产出任何正文（流已正常结束，但没有一个 content 帧）："
        "请确认端点按 OpenAI 兼容协议返回 choices[].delta.content。"
    )


async def _iter_stream_items(lines: AsyncIterator[str]) -> AsyncIterator[tuple[str, str]]:
    """解析 OpenAI 兼容的流式 SSE，交出三类条目（kind, text）：

    - ``("content", 正文)``：进答案
    - ``("reasoning", 思维链片段)``：思考型模型的 ``delta.reasoning_content``，**不进答案**，
      原样交出去供前端折叠展示，同时进 turn.reasoning 等着落库
    - ``("finish", finish_reason)``：收尾原因，正文为空时它是唯一的诊断线索

    实测形状（思考模型逐帧只给一个字）：无正文的帧写的是 ``"content": null`` 而不是缺键，
    首帧甚至是空串，所以两处都靠真值判定而不是 `in delta`；同一帧还可能同时带
    ``content: null`` 与 ``reasoning_content: "1"``。

    上游可能混入注释心跳帧（":" 开头）与空行，一律跳过；单帧 JSON 坏掉也只跳过而不
    中断整条流——答案已经生成到一半，为一帧噪声把用户已看到的半段废掉不值。
    """
    async for line in lines:
        if not line or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            if data == "[DONE]":
                return
            continue
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            logger.warning("流式帧不是合法 JSON，已跳过：%r", data[:120])
            continue
        choices = payload.get("choices") or []
        if not choices:
            continue
        choice = choices[0] or {}
        delta = choice.get("delta") or {}
        if delta.get("reasoning_content"):
            yield "reasoning", str(delta["reasoning_content"])
        content = delta.get("content")
        if content:
            yield "content", str(content)
        reason = choice.get("finish_reason")
        if reason:
            yield "finish", str(reason)


class ChatService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self.conversations = ConversationRepository(session)
        self.msgs = MessageRepository(session)
        self.kbs = KnowledgeBaseRepository(session)
        self.docs = KbDocumentRepository(session)
        self.chunks = KbChunkRepository(session)

    # ==================== 一轮问答的现场准备 ====================
    async def prepare(
        self,
        *,
        user: User | None,
        content: str,
        conversation_id: int | None = None,
        kb_ids: list[int] | None = None,
        guest_history: Sequence[tuple[str, str]] = (),
        enable_thinking: bool = False,
    ) -> Turn:
        question = (content or "").strip()
        if not question:
            raise ChatError("问题不能为空", 422)

        if user is None:
            return await self._prepare_guest(
                question=question,
                conversation_id=conversation_id,
                kb_ids=kb_ids,
                guest_history=guest_history,
                enable_thinking=enable_thinking,
            )
        return await self._prepare_user(
            user=user,
            question=question,
            conversation_id=conversation_id,
            kb_ids=kb_ids,
            enable_thinking=enable_thinking,
        )

    async def _prepare_guest(
        self,
        *,
        question: str,
        conversation_id: int | None,
        kb_ids: list[int] | None,
        guest_history: Sequence[tuple[str, str]],
        enable_thinking: bool,
    ) -> Turn:
        """游客：不落库、不认会话号，检索范围只允许公开库。"""
        if conversation_id is not None:
            # 会话 id 是登录态的读历史入口；游客带上来要么是前端 bug，要么是想撞库
            raise ChatError("游客问答不接受 conversation_id", 400)
        scope = await self._guest_scope(kb_ids)
        ep = await self._llm_endpoint()
        chunks, notices = await self._build_context(scope, question)
        # 尾部窗口：超预算先丢**最旧**的，与登录态"取最近 N 条"同构
        history = list(guest_history)[-settings.chat_context_window:]
        return Turn(
            is_guest=True,
            conversation_id=None,
            title=None,
            user_id=None,
            user_name=None,
            model_name=ep.get("model") or None,
            messages=build_llm_messages(question=question, history=history, chunks=chunks),
            citations=[c.citation(i) for i, c in enumerate(chunks, start=1)],
            llm=ep,
            notices=notices,
            enable_thinking=enable_thinking,
        )

    async def _prepare_user(
        self,
        *,
        user: User,
        question: str,
        conversation_id: int | None,
        kb_ids: list[int] | None,
        enable_thinking: bool,
    ) -> Turn:
        conversation = await self._resolve_conversation(
            user=user, conversation_id=conversation_id, question=question, kb_ids=kb_ids
        )
        # 历史必须在插入本轮 user 行**之前**读：否则窗口里会多出一条刚写进去的问题
        history_rows = await self.msgs.list_by_conversation(
            conversation.id, limit=settings.chat_context_window
        )
        history = [(m.role, m.content) for m in history_rows]

        await self._persist_question(conversation, user, question)
        await self._session.commit()  # 用户消息先落库：后面任何一步炸都不丢这半边账

        scope = await self._user_scope(conversation)
        ep = await self._llm_endpoint()
        chunks, notices = await self._build_context(scope, question)
        return Turn(
            is_guest=False,
            conversation_id=conversation.id,
            title=conversation.title,
            user_id=user.id,
            user_name=user.username,
            model_name=ep.get("model") or None,
            messages=build_llm_messages(question=question, history=history, chunks=chunks),
            citations=[c.citation(i) for i, c in enumerate(chunks, start=1)],
            llm=ep,
            notices=notices,
            enable_thinking=enable_thinking,
        )

    async def _resolve_conversation(
        self, *, user: User, conversation_id: int | None, question: str, kb_ids: list[int] | None
    ) -> Conversation:
        if conversation_id is None:
            conv = Conversation(
                user_id=user.id,
                title=question[:TITLE_MAX_CHARS],
                kb_ids=kb_ids,  # null=沿用"名下全部库"的动态语义，不快照 id
                # 与 create_time 同一个时钟：详见 ConversationRepository.touch 的注释
                last_message_at=func.now(),
                message_count=0,
                create_user_id=user.id,
                create_by=user.username,
            )
            await self.conversations.create(conv)
            return conv
        conv = await self.conversations.get_by_id(conversation_id)
        if conv is None:
            raise ChatError("会话不存在或已删除", 404)
        if conv.user_id != user.id:
            raise ChatError("无权访问该会话", 403)
        return conv

    async def _persist_question(self, conv: Conversation, user: User, question: str) -> None:
        seq = await self.msgs.next_seq(conv.id)
        await self.msgs.create(
            Message(
                conversation_id=conv.id,
                role="user",
                content=question,
                seq=seq,
                status="ok",
                create_user_id=user.id,
                create_by=user.username,
            )
        )

    # ==================== 检索范围 ====================
    async def _user_scope(self, conv: Conversation) -> list[int]:
        if conv.kb_ids:
            return [int(x) for x in conv.kb_ids]
        if conv.kb_ids is not None:
            return []  # 建会话时显式选了 0 个库（空数组）：没得查，不是"全部"
        return [kb.id for kb in await self.kbs.list_by_owner(conv.user_id)]

    async def _guest_scope(self, kb_ids: list[int] | None) -> list[int]:
        public = [kb.id for kb in await self.kbs.list_public()]
        if not kb_ids:
            return public
        allowed = set(public)
        denied = [x for x in kb_ids if x not in allowed]
        if denied:
            # 不区分"不存在"与"未公开"：一句 detail 就足够泄露别人的库号
            raise ChatError("指定的知识库不存在或未公开", 403)
        return list(kb_ids)

    async def _build_context(
        self, kb_ids: Sequence[int], question: str
    ) -> tuple[list[ContextChunk], list[str]]:
        """并行召回 + 跨库融合 + 取正文（+ 可选重排）；任一跳失败只影响它自己那一路。

        第二个返回值是**给用户看**的降级说明。为什么不能只写日志：降级后模型照常作答，
        答案看起来与平时一模一样，用户却不知道这一轮根本没有库内依据——日志只有运维会看，
        这句话必须跟着答案走。
        """
        if not kb_ids:
            return [], ["本轮未选择知识库，回答不依据库内资料。"]
        # 启用与否在召回**之前**判：扩池这件事发生在融合层的截取上，到取完正文再问就来不及了
        rerank_ep = await RerankConfigService(self._session).get_active_endpoint()
        pool_k = settings.rerank_candidate_n if rerank_ep else None
        candidates, notices = await self._retrieve(list(kb_ids), question, top_k=pool_k)
        chunks = await self._load_context(candidates)
        if candidates and not chunks:
            notices.append("召回到的资料均无可用正文（向量未落成或文档已删），本轮未引用库内内容。")
            return chunks, notices
        if rerank_ep and len(chunks) > 1:
            # 单条没什么可重排的：省一跳，也免得上游对单文档请求行为不一致时抖动次序
            chunks, degrade = await self._rerank(question, chunks, rerank_ep)
            if degrade:
                notices.append(degrade)
            chunks = chunks[: settings.retrieval_top_k]
        return chunks, notices

    async def _search_one(self, kb_id: int, query: str) -> list[Mapping[str, Any]]:
        # 每库多要一些（candidate 而非 top_k）：归一化与名次分都要在库内看得够深，
        # 只拿前 5 条来融合，尾部候选之间的真实差距就被裁掉了
        return await ingest_client.search_kb(kb_id, query, top_k=settings.retrieval_candidate_k)

    async def _retrieve(
        self, kb_ids: list[int], query: str, top_k: int | None = None
    ) -> tuple[list[Candidate], list[str]]:
        if not settings.vector_service_url.strip():
            logger.info("向量服务未配置，本轮问答降级为无上下文")
            return [], ["向量检索服务未配置，本轮回答未引用知识库内容。"]
        # return_exceptions：一跳失败不该废掉其余库已经召回到手的结果
        results = await asyncio.gather(
            *(self._search_one(kb_id, query) for kb_id in kb_ids), return_exceptions=True
        )
        per_kb: list[tuple[int, Sequence[Mapping[str, Any]]]] = []
        failed: list[str] = []
        for kb_id, res in zip(kb_ids, results):
            if isinstance(res, BaseException):
                logger.warning(
                    "库 %s 召回失败，本轮按剩余库作答：%s", kb_id, str(res)[:200]
                )
                failed.append(f"库 {kb_id}：{str(res)[:120]}")
                continue
            per_kb.append((kb_id, res))
        notices: list[str] = []
        if failed:
            # 全失败与部分失败是两件事：部分失败时答案仍有依据，只是范围小了
            if per_kb:
                notices.append(
                    f"{len(failed)}/{len(kb_ids)} 个知识库检索失败（{'；'.join(failed)}），"
                    "本轮仅依据其余知识库作答。"
                )
            else:
                logger.warning("全部 %s 路召回均失败，本轮降级为无上下文", len(kb_ids))
                notices.append(
                    f"全部 {len(kb_ids)} 个知识库检索失败（{'；'.join(failed)}），"
                    "本轮回答未引用知识库内容。"
                )
        candidates = fuse_candidates(per_kb, top_k=top_k)
        # 只在一跳都没坏时报"未命中"：全失败上面已经说过了，叠两句是噪声
        if not candidates and per_kb:
            notices.append("知识库中未检索到与问题相关的资料，本轮回答未引用库内内容。")
        return candidates, notices

    async def _load_context(self, candidates: list[Candidate]) -> list[ContextChunk]:
        """按融合次序取正文；向量未落成或行已删的候选就地剔除。"""
        if not candidates:
            return []
        rows = await self.chunks.list_searchable_by_ids([c.chunk_id for c in candidates])
        by_id = {r.id: r for r in rows}
        doc_ids = {c.document_id for c in candidates}
        names = {d.id: d.name for d in await self.docs.list(KbDocument.id.in_(list(doc_ids)))}
        out: list[ContextChunk] = []
        for c in candidates:
            row = by_id.get(c.chunk_id)
            if row is None:
                logger.warning("召回候选 %s 在 MySQL 无可用正文（向量未落成或已删），已跳过", c.chunk_id)
                continue
            out.append(
                ContextChunk(
                    chunk_id=c.chunk_id,
                    document_id=c.document_id,
                    kb_id=c.kb_id,
                    doc_name=names.get(c.document_id, "未知文档"),
                    content=row.content,
                    section_path=row.section_path,
                    page_start=row.page_start,
                    page_end=row.page_end,
                    score=c.score,
                )
            )
        return out

    async def _rerank(
        self, question: str, chunks: list[ContextChunk], ep: dict[str, Any]
    ) -> tuple[list[ContextChunk], str | None]:
        """一跳精排：把 (query, 正文) 对发 {base}/rerank，按 relevance_score 重排并改写分。

        返回 (重排后的 chunks, 降级说明或 None)。失败一律不分原因回退融合序并附一句
        说明：重排是可选的增益层，它不可用不该把这轮问答拦下来；但"没重排"必须让用户
        看见，与检索降级的 notices 同一约定。不重试：前台同步链路，重试只拉长首 token，
        而回退后的次序本来就有意义（那是融合序，不是乱序）。

        score 改写为 relevance_score：它是绝对相关度且跨库可比（不像召回分那样受
        collection 量级影响），与最终次序一致；回退时保持融合分不动。
        """
        payload: dict[str, Any] = {
            "query": question,
            "documents": [c.content for c in chunks],
            "top_n": len(chunks),  # 全量回来：截断是编排层的事，上游只管排序
        }
        if ep.get("model"):  # model 选填（自建服务常不需），与配置域各请求同规
            payload["model"] = ep["model"]
        headers: dict[str, str] = {}
        if ep.get("api_key"):
            headers["Authorization"] = f"Bearer {ep['api_key']}"
        try:
            async with httpx.AsyncClient(timeout=settings.rerank_timeout_seconds) as client:
                resp = await client.post(_rerank_url(ep["base_url"]), json=payload, headers=headers)
            if resp.status_code // 100 != 2:
                raise ValueError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            order = _rerank_order(resp.json(), len(chunks))
        except Exception as exc:  # noqa: BLE001 - 这一层的兜底就是回退，不分原因
            logger.warning("重排失败，本轮按融合序作答：%s", str(exc)[:200])
            return chunks, f"重排序服务不可用（{str(exc)[:120]}），本轮按融合排序作答。"
        return [replace(chunks[idx], score=score) for idx, score in order], None

    # ==================== 生成与收尾 ====================
    async def _llm_endpoint(self) -> dict[str, Any]:
        """选用端点必须在**花钱的动作之前**判定：配置缺失就 400 返回，
        不能先烧完 embedding 再告知用户"没法生成"。"""
        ep = await LlmConfigService(self._session).get_active_endpoint()
        if ep is None:
            raise ChatError("尚未配置 LLM 端点：请管理员在「设置 → AI 服务配置」登记并选用", 400)
        return ep

    async def _llm_events(
        self, turn: Turn, client: httpx.AsyncClient
    ) -> AsyncIterator[tuple[str, str]]:
        """一跳：发流式请求并把上游帧转成条目；非 2xx 抛 LlmUpstreamError 给重试判据。

        `enable_thinking` **无条件带值**而不是为 false 时省掉这个键：实测不发给上游时它
        默认就在思考，省键等于把"默认关闭"这条口径输掉。代价是碰到严格校验未知键的上游
        （自建 vLLM 那类）会直接 400，按定稿不做自动降级——上游的报错原话会经
        LlmUpstreamError 透到用户眼前，看得到才改得动。
        """
        payload: dict[str, Any] = {
            "messages": turn.messages,
            "stream": True,
            "enable_thinking": turn.enable_thinking,
        }
        if turn.model_name:  # model 选填（自建端点常不需），与配置域各请求同规
            payload["model"] = turn.model_name
        headers = {"Accept": "text/event-stream"}
        if turn.llm.get("api_key"):
            headers["Authorization"] = f"Bearer {turn.llm['api_key']}"
        async with client.stream(
            "POST", chat_url(turn.llm["base_url"]), json=payload, headers=headers
        ) as resp:
            if resp.status_code // 100 != 2:
                body = ((await resp.aread()).decode("utf-8", "replace"))[:200]
                raise LlmUpstreamError(
                    f"生成失败（HTTP {resp.status_code}）：{body}",
                    status_code=resp.status_code,
                    retry_after=_retry_after_seconds(resp),
                )
            async for item in _iter_stream_items(resp.aiter_lines()):
                yield item

    async def stream_turn(self, turn: Turn) -> AsyncIterator[tuple[str, str]]:
        """边收边 yield 条目：``("delta", 正文)``、``("reasoning", 思维链)``、``("status", 进度)``，
        正文与思维链分别同步进 turn.buffer 与 turn.reasoning，进度不落任何账。

        本函数**不做持久化**：收尾是 finalize 的事，由调用方在正常/失败/断开三条路上
        各调一次。生成器里塞 await 落库会让"客户端断开"这种收尾时机变成未定义行为。

        重试只在 turn.buffer 为空时发生：已经吐出正文后再重发，用户看到的是重复段落，
        那比一次失败更难解释。进度靠 yield 交出去而不是另开一个轮询队列：生成器自己
        就是那个能一边等一边说话的口子，外加一层轮询只会把重试写成两处。本函数是
        纯 HTTP，不碰请求 session（与 routes 的约定一致）。

        status 条目如今只承担重试播报："模型在想"不再需要它代劳——思考模型逐帧都带
        reasoning_content，真实思考内容本身就是最好的进度条。前端看到重试帧也该把
        思考区清空：它要跟着重试从头再想一遍。

        关掉深度思考时 reasoning 条目在本层直接丢弃（既不出流也不进 turn.reasoning，于是
        finalize 落 NULL）：挡在这里而不是 _llm_events，是因为那一跳的活是解析帧，
        要不要收这些帧是本轮的策略而不是协议的事。
        """
        attempts = max(1, settings.llm_retry_max_attempts)
        timeout = httpx.Timeout(
            LLM_READ_TIMEOUT, connect=LLM_CONNECT_TIMEOUT, read=LLM_READ_TIMEOUT, write=10.0
        )
        finish_reason = ""
        try:
            # client 在重试环**外层**：重试那一跳不必重建连接池，而每跳开一个新 client
            # 会把 TLS 握手的钱再付一遍
            async with httpx.AsyncClient(timeout=timeout) as client:
                for attempt in range(1, attempts + 1):
                    try:
                        async for kind, text in self._llm_events(turn, client):
                            if kind == "content":
                                turn.buffer.append(text)
                                yield "delta", text
                            elif kind == "reasoning":
                                if not turn.enable_thinking:
                                    # 开关关掉就不该看见思考过程：碰到无视 enable_thinking 的
                                    # 上游时，这一句把仍然吐来的草稿挡在流与库之外（token 已付但不入账）
                                    continue
                                # 思维链原样流出去（前端实时展开），同时留一份给 finalize 落库
                                turn.reasoning.append(text)
                                yield "reasoning", text
                            elif kind == "finish":
                                finish_reason = text
                        break
                    except (LlmUpstreamError, httpx.TransportError) as exc:
                        delay = _retry_delay(attempt, exc)
                        tail = ""
                        if turn.buffer and delay is not None and attempt < attempts:
                            # 已经开口就不能重说一遍：本该重试的也强制收敛为失败
                            delay = None
                            tail = "；已产出部分正文，故不重试（这部分仍会落库）"
                        if delay is None or attempt >= attempts:
                            raise ChatError(
                                _llm_failure_message(exc, attempt) + tail, 502
                            ) from exc
                        # 重发就是重新想一遍：上一跳那份没写完的草稿得丢掉，否则
                        # turn.reasoning 里会拼上两段不同尝试的推理，与最终答案对不上
                        turn.reasoning.clear()
                        yield "status", (
                            f"模型服务瞬时故障，{delay:g}s 后第 {attempt + 1}/{attempts} 次重试"
                        )
                        await asyncio.sleep(delay)
        except ChatError:
            raise
        except Exception as exc:  # noqa: BLE001 - 未预期异常也给统一的"调用模型失败"口径
            logger.exception("调用模型未预期异常")
            raise ChatError(
                f"调用模型失败：{type(exc).__name__}: {str(exc)[:200]}", 502
            ) from exc
        if not turn.buffer:
            # 一帧正文都没有：给原因而不是交白卷（与 finalize 里那行"（未产出内容）"相配）
            raise ChatError(_empty_answer_hint(finish_reason), 502)

    async def complete(self, turn: Turn) -> str:
        """非流式：整段收完再返回（SSE 之外的另一条协议，语义等价）。

        进度与思维链条目在一次性应答里没有逐帧去处，直接丢弃；但思维链已经攒进
        turn.reasoning，调用方可从 Turn 取到全文随应答一并给出（重试也照常发生）。
        """
        async for _ in self.stream_turn(turn):
            pass
        return turn.partial_text

    async def finalize(self, turn: Turn, status: str, *, elapsed_ms: int | None = None) -> int | None:
        """落 assistant 行 + 刷新会话活跃态；游客态与重复调用都是空转。

        用**独立会话**（AsyncSessionLocal）而不是请求作用域那个 session：收尾发生在
        流式之后，此时请求会话可能已经随响应结束被依赖层关掉，而断开场景下它更可能
        处于回滚态——把一个已经落地的账本压在一条随时会断的连接上不值。

        `elapsed_ms` 由调用方算好传进来而不是这里自己记：计时起点在请求刚进路由（含
        prepare 的鉴权/建会话/落问题行/多库检索），Turn 出生时这一段已经花掉了，让服务层
        自己起表只会把"慢在检索"的轮次报成很快。失败与中断同样要带：那一段时间确实花给了
        这次提问，而"刚失败的那轮到底跑了多久"恰恰是要看的东西。
        """
        if turn.is_guest or turn.finalized or turn.conversation_id is None:
            return None
        turn.finalized = True
        text = turn.partial_text
        async with AsyncSessionLocal() as session:
            msg_repo = MessageRepository(session)
            conv_repo = ConversationRepository(session)
            seq = await msg_repo.next_seq(turn.conversation_id)
            row = Message(
                conversation_id=turn.conversation_id,
                role="assistant",
                content=text if text else "（未产出内容）",
                # 与正文同进退：中断/失败时已产出的思维链也是付过钱的，不能只留正文那份
                reasoning=turn.partial_reasoning or None,
                # NULL 与 0 不同：前者是"这个列上线前的行没记过"，后者会被读成"瞬间答完"
                elapsed_ms=elapsed_ms,
                seq=seq,
                citations=turn.citations or None,
                status=status,
                model_name=turn.model_name,
                create_user_id=turn.user_id or 0,
                create_by=turn.user_name or "system",
            )
            session.add(row)
            await session.flush()
            # 一轮 = user + assistant 两行；Turn 存在即 user 行已提交，这个 +2 才是准数
            await conv_repo.touch(turn.conversation_id, bump_count=2)
            await session.commit()
            return int(row.id)

    # ==================== 会话管理 ====================
    async def list_conversations(
        self, *, user: User, page: int = 1, page_size: int = 20, q: str | None = None
    ) -> tuple[list[Conversation], int]:
        rows = await self.conversations.list_by_user(
            user.id, offset=(page - 1) * page_size, limit=page_size, q=q
        )
        return rows, await self.conversations.count_by_user(user.id, q=q)

    async def _owned(self, user: User, conversation_id: int) -> Conversation:
        conv = await self.conversations.get_by_id(conversation_id)
        if conv is None:
            raise ChatError("会话不存在或已删除", 404)
        if conv.user_id != user.id:
            raise ChatError("无权访问该会话", 403)
        return conv

    async def list_messages(self, *, user: User, conversation_id: int) -> list[Message]:
        conv = await self._owned(user, conversation_id)
        return await self.msgs.list_by_conversation(conv.id)

    async def rename(self, *, user: User, conversation_id: int, title: str) -> Conversation:
        conv = await self._owned(user, conversation_id)
        await self.conversations.touch(conv.id, title=title.strip()[:255] or conv.title)
        await self._session.commit()
        await self._session.refresh(conv)
        return conv

    async def delete(self, *, user: User, conversation_id: int) -> None:
        """软删会话：消息行**不跟着软删**——历史靠会话的 del_flag 一次性隐掉，
        逐行刷 messages 既慢又给"会话恢复"留下对不上的残局。"""
        conv = await self._owned(user, conversation_id)
        conv.update_user_id = user.id
        conv.update_by = user.username
        await self.conversations.soft_delete(conv)
        await self._session.commit()
