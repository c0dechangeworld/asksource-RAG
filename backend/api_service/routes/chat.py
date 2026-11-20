"""问答与会话路由。

`POST /chat` 是全站唯一一条对游客开放的业务写接口（挂在 `OptionalUser` 上）：登录态
有状态（会话/消息落库），游客态无状态（前端回传历史，服务端一行不写）。会话 CRUD 仍
一律 `CurrentUser`——游客的历史在浏览器本地，服务端没有可读可删的东西。

事件集：`meta`（会话身份 + 引用 + 本轮降级说明 notices）→ `status`*（重试退避等瞬时进度）/
`reasoning`*（思维链片段）/ `delta`*（正文）→ `done` / `error`。三者的分工是存活时长的差异：
`status` 说完就该被下一段正文顶掉；`reasoning` 跟着答案一起留在气泡上（可折叠）；
`notices` 给这一轮定性，得跟着答案一直挂着。`done`/`error` 都带 `elapsed_ms`：
本轮整段耗时（包括 prepare 里的鉴权/落问题行/检索，不只是模型那一跳）由这里起表。

流式收尾的三处细节都写在 `_sse_stream` 附近，核心是一条：**已经付过账的 token 不能因为
一次断连就凭空消失**，所以正常/失败/断开三条退出路径都必须落到 `finalize`。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from api_service.deps import CurrentUser, DBSession, OptionalUser
from api_service.services.chat_service import ChatError, ChatService, Turn
from common.schemas.chat import (
    ChatRequest,
    ChatResponse,
    ConversationOut,
    ConversationUpdate,
    MessageOut as ChatMessageOut,
    PageConversationOut,
)
from common.schemas.token import MessageOut

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/kb/v1", tags=["chat"])

# 两帧之间静默多久插一行 SSE 注释保活：LLM 首 token 可能等几十秒（VLM 实测近 50s），
# 链路上的网关/前端 fetch 空闲超时多在 30~60s，静默到那个点就会被从中间掐断。
KEEPALIVE_SECONDS = 15.0

# 客户端断开时收尾是"发了就不管"的 task；不持引用的 task 可能被 GC 掉而静默不执行
# （asyncio 官方文档明说的坑），故用模块级集合钉住，跑完再摘。
_PENDING_FINALIZE: set[asyncio.Task] = set()


def _to_http(exc: ChatError) -> HTTPException:
    return HTTPException(status_code=exc.code, detail=exc.message)


def _frame(event: str, data: Any) -> str:
    """一帧 SSE。ensure_ascii=False 让中文按 UTF-8 原样出，体积与可读性都好。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _elapsed_ms(started: float) -> int:
    """从 `started`（perf_counter 快照）到此刻的毫秒数。

    用单调时钟而不是两个 wall clock 相减：系统时间被 NTP 往回拽一下就会算出负耗时，
    而这种数字一旦落库很难解释。max(0, …) 是同样理由的兜底。
    """
    return max(0, int((time.perf_counter() - started) * 1000))


def _schedule_finalize(
    service: ChatService, turn: Turn, outcome: str, elapsed_ms: int
) -> None:
    """把收尾交给独立 task——调用点正被取消，在自己身上 await 会跟着一起被取消。

    `create_task` 后不 await 是故意的：Shield/await 都做不了"我一定要执行完，但你别
    再等我"这件事，只有把生命交给事件循环才行。落库失败在此处无法再告知用户（连接
    已经断了），所以只能记日志，这是这条路唯一的代价。
    """
    task = asyncio.create_task(service.finalize(turn, outcome, elapsed_ms=elapsed_ms))
    _PENDING_FINALIZE.add(task)
    task.add_done_callback(_PENDING_FINALIZE.discard)


async def _stream_with_keepalive(
    service: ChatService, turn: Turn
) -> AsyncIterator[tuple[str, str]]:
    """转发服务层条目（``("delta"|"reasoning"|"status", 文本)``），并在长时间无输出时插 `: ping` 注释帧。

    不能直接 `asyncio.wait_for(agen.__anext__(), ...)`：超时会给挂起的 anext 发
    CancelledError，那会**顺带关掉上游生成器**，保活反而把流掐了。所以先 ensure_future
    拿到 task，超时只发注释、task 原地继续等——被等的那个动作一次都没有被取消过。

    思考模型在出正文前会连续交 reasoning 条目，重试退避前会先交一个 status 条目，两者都是
    真输出——保活帧只为"真的一点声音都没有"那种情况兜底。
    """
    agen = service.stream_turn(turn)
    pending = asyncio.ensure_future(agen.__anext__())
    try:
        while True:
            done, _ = await asyncio.wait({pending}, timeout=KEEPALIVE_SECONDS)
            if not done:
                yield ": ping\n\n"  # 保住的是注释帧，不是事件：前端 parseFrame 会跳过
                continue
            try:
                item = pending.result()
            except StopAsyncIteration:
                return
            pending = asyncio.ensure_future(agen.__anext__())
            yield item
    finally:
        # 正常走完时 pending 已带着 StopAsyncIteration 结束（cancel 是空操作）；
        # 异常/断开退出时这一句负责把还在等上游的 task 收掉，别留孤儿继续烧 token
        pending.cancel()


async def _sse_stream(service: ChatService, turn: Turn, started: float) -> AsyncIterator[str]:
    """SSE 事件流：`meta` → `status`* / `reasoning`* / `delta`* → `done`，出错则 `error` 收尾。

    依赖层的请求 session 在**响应体开始发送之前**就已经退出（FastAPI 0.106 起的规矩），
    所以本函数里绝不能用 service 的请求态方法（prepare/会话管理那些）——只有 `stream_turn`
    （纯 HTTP）与 `finalize`（自开独立 session）是安全的。这一点是这段代码的承重墙。

    条目类型直接当帧名用（服务层只交 delta/reasoning/status 三种），多一种事件不必在这里再加一个 if 分支。

    `started` 是路由入口拍的时钟快照，耗时就在此处算、在 finalize **之前**：量的是"用户
    等到最后一个字"，把落库自己花的那几十毫秒也算进去就成了自报成绩单好看一点。
    """
    meta: dict[str, Any] = {
        "conversation_id": turn.conversation_id,
        "title": turn.title,
        "citations": turn.citations,
        # 降级说明在生成开始前就定了，靠 meta 带而不是发一堆单帧。
        # 这样一次性应答也能用同一个字段名给出去，前端不必为"流式有、非流式没"写两套
        "notices": turn.notices,
    }
    try:
        yield _frame("meta", meta)
        async for kind, text in _stream_with_keepalive(service, turn):
            yield _frame(kind, {"text": text})
    except ChatError as exc:
        elapsed = _elapsed_ms(started)
        message_id = await service.finalize(turn, "failed", elapsed_ms=elapsed)
        yield _frame("error", {"detail": exc.message, "conversation_id": turn.conversation_id,
                               "message_id": message_id, "elapsed_ms": elapsed})
        return
    except (asyncio.CancelledError, GeneratorExit):
        # 客户端断开（关页/切会话点停止）：把已产出的部分交独立 task 落库后原样抛出。
        # 耗时在这一刻就定下来：后面的落库与事件循环排队都不算用户等的时间
        _schedule_finalize(service, turn, "interrupted", _elapsed_ms(started))
        raise
    except Exception:  # noqa: BLE001 - 流已经开头发出去了，状态码没用，只能走 error 事件
        logger.exception("问答流式生成未预期异常")
        elapsed = _elapsed_ms(started)
        message_id = await service.finalize(turn, "failed", elapsed_ms=elapsed)
        yield _frame("error", {"detail": "生成中断，请稍后重试", "conversation_id": turn.conversation_id,
                               "message_id": message_id, "elapsed_ms": elapsed})
        return
    elapsed = _elapsed_ms(started)
    message_id = await service.finalize(turn, "ok", elapsed_ms=elapsed)
    yield _frame("done", {"message_id": message_id, "conversation_id": turn.conversation_id,
                          "elapsed_ms": elapsed})


# ==================== 问答 ====================
@router.post(
    "/chat",
    summary="知识库问答（登录态带历史，游客态无状态；双轨同一路由）",
    response_model=None,
)
async def chat(payload: ChatRequest, session: DBSession, user: OptionalUser):
    # 表从进路由就按下：耗时要说的是"这次提问花多久"，那 prepare 里的鉴权、建会话、
    # 落问题行与多库检索都得算在内，只从 stream_turn 起表会把慢在检索的那些轮报成很快
    started = time.perf_counter()
    service = ChatService(session)
    try:
        turn = await service.prepare(
            user=user,
            content=payload.content,
            conversation_id=payload.conversation_id,
            kb_ids=payload.kb_ids,
            # 登录态一律忽略上行的 messages：上下文以库内为准，前端能写的历史等于能伪造的历史
            guest_history=[(m.role, m.content) for m in payload.messages],
            # 逐轮开关：两条轨都走同一个入口，游客与登录拿到的能力面不能一边有一边没
            enable_thinking=payload.enable_thinking,
        )
    except ChatError as exc:
        # prepare 阶段的错误都发生在流开始之前，此时还能规矩地给状态码
        raise _to_http(exc) from exc

    if not payload.stream:
        try:
            answer = await service.complete(turn)
        except ChatError as exc:
            await service.finalize(turn, "failed", elapsed_ms=_elapsed_ms(started))
            raise _to_http(exc) from exc
        elapsed = _elapsed_ms(started)
        message_id = await service.finalize(turn, "ok", elapsed_ms=elapsed)
        return ChatResponse(
            conversation_id=turn.conversation_id,
            message_id=message_id,
            answer=answer,
            citations=turn.citations,
            notices=turn.notices,
            # 一次性应答没有逐帧去处，但思维链已在 Turn 里，整段交给调用方自己折叠
            reasoning=turn.partial_reasoning,
            elapsed_ms=elapsed,
        )

    return StreamingResponse(
        _sse_stream(service, turn, started),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # nginx 系默认会缓冲响应，一缓冲就看不出是流式了；这个头是给反代看的
            "X-Accel-Buffering": "no",
        },
    )


# ==================== 会话管理（仅登录） ====================
@router.get(
    "/conversations",
    response_model=PageConversationOut,
    summary="我的会话列表（分页，支持标题模糊匹配）",
)
async def list_conversations(
    session: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, Query(ge=1, description="页码，从 1 开始")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页条数")] = 20,
    q: Annotated[str | None, Query(max_length=255, description="标题模糊匹配")] = None,
):
    rows, total = await ChatService(session).list_conversations(
        user=current_user, page=page, page_size=page_size, q=q
    )
    return PageConversationOut(
        items=[ConversationOut.model_validate(r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/conversations/{conversation_id}/messages",
    response_model=list[ChatMessageOut],
    summary="会话内全量消息（含 citations，供回看）",
)
async def list_messages(conversation_id: int, session: DBSession, current_user: CurrentUser):
    try:
        rows = await ChatService(session).list_messages(user=current_user, conversation_id=conversation_id)
    except ChatError as exc:
        raise _to_http(exc) from exc
    return [ChatMessageOut.model_validate(m) for m in rows]


@router.patch(
    "/conversations/{conversation_id}",
    response_model=ConversationOut,
    summary="重命名会话",
)
async def rename_conversation(
    conversation_id: int, payload: ConversationUpdate, session: DBSession, current_user: CurrentUser
):
    try:
        conv = await ChatService(session).rename(
            user=current_user, conversation_id=conversation_id, title=payload.title
        )
    except ChatError as exc:
        raise _to_http(exc) from exc
    return ConversationOut.model_validate(conv)


@router.delete(
    "/conversations/{conversation_id}",
    response_model=MessageOut,
    status_code=status.HTTP_200_OK,
    summary="删除会话（软删；消息行不级联，靠会话 del_flag 一次性隐掉）",
)
async def delete_conversation(
    conversation_id: int, session: DBSession, current_user: CurrentUser
):
    try:
        await ChatService(session).delete(user=current_user, conversation_id=conversation_id)
    except ChatError as exc:
        raise _to_http(exc) from exc
    return MessageOut(detail="会话已删除")
