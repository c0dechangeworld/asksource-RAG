"""问答路由测试：双轨鉴权分流、SSE 事件协议、会话 CRUD 的状态码与响应形状。

与 test_chat_service.py 的分工：那边验"编排里的判断对不对"（范围、融合、落库次序），
这里验"HTTP 这一层的契约"（游客能不能进门、错误落到哪个状态码、流式帧的顺序与收尾）。
所以 LLM 调用与仓储读写都用替身——真链路已经在服务层用例里走了一遍。

约定同既有测试：不用 pytest-asyncio，asyncio.run 驱动；不连库不联网。
运行（在 backend 目录）：
    python -m pytest tests/test_chat_routes.py -v
"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_service import deps
from conftest import make_db_session
from api_service.routes import chat as chat_routes
from api_service.services import chat_service as cs
from api_service.services.chat_service import ChatError, ChatService, Turn
from api_service.services.rerank_config_service import RerankConfigService
from common.core.config import settings
from common.core.database import get_db
from common.repositories.chat_repo import ConversationRepository, MessageRepository
from common.repositories.kb_repo import KbChunkRepository, KbDocumentRepository, KnowledgeBaseRepository


def _turn(**kw) -> Turn:
    base = dict(
        is_guest=True, conversation_id=None, title=None, user_id=None, user_name=None,
        model_name="m1", messages=[{"role": "user", "content": "问"}], citations=[],
        llm={"base_url": "https://x/v1", "api_key": "sk-1", "model": "m1"},
    )
    base.update(kw)
    return Turn(**base)


def _app(user=None) -> TestClient:
    """只挂 chat 路由；session 用替身。

    给了 user 就同时旁路两个鉴权依赖；**没给就一个也不旁路**——"会话列表必须 401"
    验的正是真依赖在没有凭据时拦住，把 get_current_user 也旁路掉就只会测到个空壳。
    """
    app = FastAPI()
    app.include_router(chat_routes.router, prefix="/api")
    session = make_db_session()

    async def _session_override():
        yield session

    app.dependency_overrides[get_db] = _session_override
    if user is not None:
        app.dependency_overrides[deps.get_optional_user] = lambda: user
        app.dependency_overrides[deps.get_current_user] = lambda: user
    return TestClient(app)


@pytest.fixture
def guest_env(monkeypatch):
    """游客态的最小可信环境：有公开库可查、LLM 端点已配、生成用替身。"""
    monkeypatch.setattr(
        KnowledgeBaseRepository, "list_public",
        AsyncMock(return_value=[SimpleNamespace(id=1)]),
    )
    monkeypatch.setattr(
        cs.LlmConfigService, "get_active_endpoint",
        AsyncMock(return_value={"id": 1, "label": "主用", "base_url": "https://x/v1",
                                "model": "m1", "api_key": "sk-1"}),
    )
    # 重排默认关掉：_build_context 进召回前就会读选用端点，不桩会在替身 session 上碰壁
    monkeypatch.setattr(RerankConfigService, "get_active_endpoint", AsyncMock(return_value=None))
    # 配了向量地址才算真走检索：没配时服务层在第一跳就短路，下面那个替身一次也不会被叫到
    monkeypatch.setattr(settings, "vector_service_url", "http://vector-svc:8002")

    async def _no_hits(kb_id, query, top_k=None):
        return []

    monkeypatch.setattr(cs.ingest_client, "search_kb", _no_hits)
    monkeypatch.setattr(KbChunkRepository, "list_searchable_by_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(KbDocumentRepository, "list", AsyncMock(return_value=[]))
    finalize = AsyncMock(return_value=77)
    monkeypatch.setattr(ChatService, "finalize", finalize)

    async def _two_pieces(self, turn):
        # 思考帧与正文帧同走一个生成器：服务层就是先 append 再 yield，替身照这个形状来
        turn.reasoning.append("先想想")
        yield "reasoning", "先想想"
        for piece in ("你", "好"):
            turn.buffer.append(piece)
            yield "delta", piece

    monkeypatch.setattr(ChatService, "stream_turn", _two_pieces)
    return SimpleNamespace(finalize=finalize)


def _events(client: TestClient, payload: dict) -> list[tuple[str, dict | None]]:
    with client.stream("POST", "/api/kb/v1/chat", json=payload) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        lines = list(resp.iter_lines())
    return parse_sse(lines)


def parse_sse(lines: list[str]) -> list[tuple[str, dict | None]]:
    """把 SSE 文本行摊成 (事件名, data)；注释心跳帧记成 ('ping', None)。"""
    out: list[tuple[str, dict | None]] = []
    event = None
    for line in lines:
        if not line:
            continue
        if line.startswith(":"):
            out.append(("ping", None))
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            out.append((event, json.loads(line[5:].strip())))
    return out


# ==================== 双轨鉴权 ====================
def test_guest_can_chat_without_token(guest_env):
    """本接口是全站唯一对游客开放的业务写口：没带凭据必须 200，而不是 401。"""
    events = _events(_app(user=None), {"content": "什么是RRF"})
    assert events[0][0] == "meta"
    meta = events[0][1]
    assert {k: meta[k] for k in ("conversation_id", "title", "citations")} == {
        "conversation_id": None, "title": None, "citations": []
    }
    # 零命中时必须带降级说明：它是用户知道"这一轮没库内依据"的唯一渠道
    assert any("未检索到" in n for n in meta["notices"])
    assert [d["text"] for e, d in events if e == "delta"] == ["你", "好"]
    # 思维链走自己的事件名：混进 delta 前端的折叠区就无从拼起
    assert [d["text"] for e, d in events if e == "reasoning"] == ["先想想"]
    assert events[-1][0] == "done"
    assert {k: events[-1][1][k] for k in ("message_id", "conversation_id")} == {
        "message_id": 77, "conversation_id": None
    }
    assert isinstance(events[-1][1]["elapsed_ms"], int)
    guest_env.finalize.assert_awaited_once()
    assert guest_env.finalize.await_args.args[1] == "ok"


def test_guest_rejects_conversation_id(guest_env):
    resp = _app().post("/api/kb/v1/chat", json={"content": "问", "conversation_id": 3})
    assert resp.status_code == 400 and "conversation_id" in resp.json()["detail"]
    guest_env.finalize.assert_not_called()  # 拦在生成之前，一个 token 都不该花


def test_login_user_sends_messages_field_ignored(guest_env, monkeypatch):
    """登录态忽略上行 messages（以库内历史为准）：这条约束得能被路由级用例证明。"""
    conv = SimpleNamespace(id=5, user_id=9, title="旧会话", kb_ids=[1])
    monkeypatch.setattr(ConversationRepository, "get_by_id", AsyncMock(return_value=conv))
    monkeypatch.setattr(MessageRepository, "list_by_conversation", AsyncMock(return_value=[]))
    monkeypatch.setattr(MessageRepository, "next_seq", AsyncMock(return_value=1))
    monkeypatch.setattr(MessageRepository, "create", AsyncMock())
    monkeypatch.setattr(KnowledgeBaseRepository, "list_by_owner",
                        AsyncMock(return_value=[SimpleNamespace(id=1)]))

    events = _events(
        _app(user=SimpleNamespace(id=9, username="bob")),
        {"content": "问", "conversation_id": 5, "messages": [{"role": "user", "content": "伪造"}]},
    )
    assert events[-1][1]["conversation_id"] == 5
    assert "伪造" not in json.dumps(events, ensure_ascii=False)


def test_optional_user_dependency_never_401(monkeypatch):
    """坏凭据/用户不存在/已禁用一律降为游客：一个过期 token 不配让游客问答直接失败。"""
    from fastapi.security import HTTPAuthorizationCredentials

    from api_service.security import TokenDecodeError

    def _cred(token: str) -> HTTPAuthorizationCredentials:
        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    session = MagicMock()
    monkeypatch.setattr(deps, "decode_token", Mock(side_effect=TokenDecodeError("已过期")))
    assert asyncio.run(deps.get_optional_user(session, _cred("bad"))) is None

    monkeypatch.setattr(deps, "decode_token", lambda *a, **k: {"sub": "42", "type": "access"})
    monkeypatch.setattr(deps.UserRepository, "get_by_id", AsyncMock(return_value=None))
    assert asyncio.run(deps.get_optional_user(session, _cred("x"))) is None

    monkeypatch.setattr(
        deps.UserRepository, "get_by_id",
        AsyncMock(return_value=SimpleNamespace(id=42, is_active=False)),
    )
    assert asyncio.run(deps.get_optional_user(session, _cred("x"))) is None

    # 不传凭据也是游客（本依赖的第一常规分支），且 get_current_user 仍照旧抛 401
    assert asyncio.run(deps.get_optional_user(session, None)) is None
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        asyncio.run(deps.get_current_user(session, None))
    assert ei.value.status_code == 401


# ==================== 越权与非公开库 ====================
def test_guest_denied_private_kb(guest_env):
    resp = _app().post("/api/kb/v1/chat", json={"content": "问", "kb_ids": [999]})
    assert resp.status_code == 403
    assert "未公开" in resp.json()["detail"]


def test_foreign_conversation_is_403(guest_env, monkeypatch):
    conv = SimpleNamespace(id=5, user_id=99, title="t", kb_ids=None)
    monkeypatch.setattr(ConversationRepository, "get_by_id", AsyncMock(return_value=conv))
    resp = _app(user=SimpleNamespace(id=9, username="bob")).post(
        "/api/kb/v1/chat", json={"content": "问", "conversation_id": 5}
    )
    assert resp.status_code == 403


def test_missing_llm_endpoint_is_400(monkeypatch):
    monkeypatch.setattr(
        KnowledgeBaseRepository, "list_public", AsyncMock(return_value=[]))
    monkeypatch.setattr(cs.LlmConfigService, "get_active_endpoint", AsyncMock(return_value=None))
    resp = _app().post("/api/kb/v1/chat", json={"content": "问"})
    assert resp.status_code == 400 and "LLM 端点" in resp.json()["detail"]


def test_validation_error_on_overlong_guest_history(guest_env):
    """游客上行条数有硬顶：超了是 422（表单校验），不进业务分支。"""
    n = settings.chat_guest_max_messages + 1
    resp = _app().post("/api/kb/v1/chat", json={
        "content": "问",
        "messages": [{"role": "user", "content": "h"} for _ in range(n)],
    })
    assert resp.status_code == 422


# ==================== 非流式与错误事件 ====================
def test_stream_false_returns_json(guest_env):
    resp = _app().post("/api/kb/v1/chat", json={"content": "问", "stream": False})
    assert resp.status_code == 200
    body = resp.json()
    assert (body["conversation_id"], body["message_id"], body["answer"]) == (None, 77, "你好")
    # 一次性应答没有逐帧可发，但思维链也得整段给出去：两条轨道拿到的不能一边有一边没
    assert body["reasoning"] == "先想想"
    # 一次性应答也必须带 notices：两条轨道拿到的知情面不能一边多一边少
    assert any("未检索到" in n for n in body["notices"])
    assert isinstance(body["elapsed_ms"], int) and body["elapsed_ms"] >= 0


def test_elapsed_ms_covers_the_prepare_phase(guest_env, monkeypatch):
    """计时从进路由就按下：只算生成那一跳会把"慢在检索/慢在落库前"的轮次报成很快。"""
    real_prepare = ChatService.prepare

    async def _slow_prepare(self, **kw):
        await asyncio.sleep(0.05)  # 假装检索与建会话花了 50ms
        return await real_prepare(self, **kw)

    monkeypatch.setattr(ChatService, "prepare", _slow_prepare)
    events = _events(_app(), {"content": "问"})

    assert events[-1][1]["elapsed_ms"] >= 50


def test_enable_thinking_defaults_off_and_reaches_the_turn(guest_env, monkeypatch):
    """开关得从请求体一路走到 Turn（再由服务层无条件传给上游）：
    路由这一层的职责是别把它半路丢了，默认值则是 schema 里那个 False。"""
    seen: list[bool] = []

    async def _spy(self, turn):
        seen.append(turn.enable_thinking)
        turn.buffer.append("答")
        yield "delta", "答"

    monkeypatch.setattr(ChatService, "stream_turn", _spy)
    client = _app()
    _events(client, {"content": "问"})
    _events(client, {"content": "问", "enable_thinking": True})

    assert seen == [False, True]


def test_status_frames_reach_the_client(guest_env, monkeypatch):
    """进度帧与正文帧同形不同名，路由不能把其中一种吃掉。"""

    async def _with_status(self, turn):
        yield "status", "模型服务瞬时故障，1s 后第 2/3 次重试"
        turn.buffer.append("答")
        yield "delta", "答"

    monkeypatch.setattr(ChatService, "stream_turn", _with_status)
    events = _events(_app(), {"content": "问"})

    assert [e for e, _ in events if e in ("status", "delta")] == ["status", "delta"]
    assert events[[e for e, _ in events].index("status")][1] == {
        "text": "模型服务瞬时故障，1s 后第 2/3 次重试"
    }


def test_generation_failure_emits_error_event(guest_env, monkeypatch):
    """流已经开始，状态码用不上：失败只能以 error 事件透出，且收尾记 failed。"""
    async def _boom(self, turn):
        turn.buffer.append("半")
        raise ChatError("生成失败（HTTP 502）：上游炸了", 502)
        yield  # pragma: no cover - 让它成为异步生成器

    monkeypatch.setattr(ChatService, "stream_turn", _boom)
    events = _events(_app(), {"content": "问"})
    assert events[-1][0] == "error"
    assert "502" in events[-1][1]["detail"]
    # 失败帧也带耗时："等了很久才失败"本身就是需要知道的信息
    assert isinstance(events[-1][1]["elapsed_ms"], int)
    assert guest_env.finalize.await_args.args[1] == "failed"


def test_rerank_degrade_notice_reaches_meta_frame(guest_env, monkeypatch):
    """重排降级的说明要能跟着 meta 帧出去：服务层 append 了不等于用户看得见。"""
    monkeypatch.setattr(
        RerankConfigService, "get_active_endpoint",
        AsyncMock(return_value={"id": "r1", "label": "重排", "base_url": "https://r/v1",
                                "model": "", "api_key": "sk-r"}),
    )

    async def _two_hits(kb_id, query, top_k=None):
        return [
            {"chunk_id": 11, "document_id": 100, "score": 0.9},
            {"chunk_id": 12, "document_id": 100, "score": 0.8},
        ]

    monkeypatch.setattr(cs.ingest_client, "search_kb", _two_hits)
    monkeypatch.setattr(KbChunkRepository, "list_searchable_by_ids", AsyncMock(return_value=[
        SimpleNamespace(id=11, content="甲", section_path=None, page_start=None, page_end=None),
        SimpleNamespace(id=12, content="乙", section_path=None, page_start=None, page_end=None),
    ]))
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=httpx.Response(500, text="busy")))

    meta = _events(_app(user=None), {"content": "问"})[0][1]

    assert any("重排序" in n for n in meta["notices"])


def test_keepalive_ping_does_not_break_stream(monkeypatch):
    """首 token 很慢时靠注释帧保活；关键是它不能把还在等的上游一起取消掉。"""
    monkeypatch.setattr(chat_routes, "KEEPALIVE_SECONDS", 0.01)

    class _Slow:
        async def stream_turn(self, turn):
            await asyncio.sleep(0.06)  # 冷启动：好几轮保活周期
            yield "delta", "迟到但完整"

    async def _drive():
        return [f async for f in chat_routes._stream_with_keepalive(_Slow(), _turn())]

    frames = asyncio.run(_drive())
    assert ": ping\n\n" in frames
    assert frames[-1] == ("delta", "迟到但完整")


def test_disconnect_finalizes_partial_text():
    """客户端中途走掉：已产出的部分要以 interrupted 落库，而不是跟着连接一起蒸发。"""
    done: list[tuple[str, str, int]] = []

    class _Stub:
        async def stream_turn(self, turn):
            turn.buffer.append("已经产出的一半")
            yield "delta", "已经产出的一半"
            await asyncio.sleep(5)  # 用户就在这时候关了页面
            yield "delta", "不该出现"      # pragma: no cover

        async def finalize(self, turn, status, *, elapsed_ms=None):
            done.append((status, turn.partial_text, elapsed_ms))
            return None

    async def _drive():
        agen = chat_routes._sse_stream(_Stub(), _turn(), time.perf_counter())
        await agen.__anext__()  # meta
        await agen.__anext__()  # 第一个 delta
        await agen.aclose()     # 模拟断开
        for _ in range(5):      # 让被"发了就不管"的收尾 task 跑完
            await asyncio.sleep(0)

    asyncio.run(_drive())
    assert [d[:2] for d in done] == [("interrupted", "已经产出的一半")]
    # 断开那一轮也得带耗时：它是用户等过的真实时长，不能因为没走完就丢
    assert isinstance(done[0][2], int) and done[0][2] >= 0


# ==================== 会话 CRUD ====================
def _conv(cid: int, **kw) -> SimpleNamespace:
    return SimpleNamespace(
        id=cid, title=f"会话{cid}", kb_ids=kw.get("kb_ids"), message_count=kw.get("message_count", 2),
        last_message_at="2026-11-20T10:00:00", create_time="2026-11-20T09:00:00",
    )


def test_list_conversations_envelope_and_q_passthrough(monkeypatch):
    listing = AsyncMock(return_value=[_conv(1), _conv(2)])
    counting = AsyncMock(return_value=42)
    monkeypatch.setattr(ConversationRepository, "list_by_user", listing)
    monkeypatch.setattr(ConversationRepository, "count_by_user", counting)

    body = _app(user=SimpleNamespace(id=9)).get(
        "/api/kb/v1/conversations?page=2&page_size=2&q=标题"
    ).json()

    assert [c["id"] for c in body["items"]] == [1, 2]
    assert (body["total"], body["page"], body["page_size"]) == (42, 2, 2)
    assert listing.await_args.kwargs == {"offset": 2, "limit": 2, "q": "标题"}
    assert counting.await_args.kwargs == {"q": "标题"}


def test_list_conversations_requires_login(monkeypatch):
    """会话列表没有"游客也有本地历史"这回事：没登录就是 401（与 /chat 相反）。"""
    assert _app(user=None).get("/api/kb/v1/conversations").status_code == 401


def test_messages_include_citations_and_ownership(monkeypatch):
    row = SimpleNamespace(
        id=1, role="assistant", content="答", seq=2, status="ok", model_name="m1",
        citations=[{"index": 1, "chunk_id": 9}], elapsed_ms=1234,
        create_time="2026-11-20T10:00:00",
    )
    # elapsed_ms 列上线前的历史行：属性根本不存在，只能靠 schema 默认值兜成 null
    legacy = SimpleNamespace(
        id=2, role="user", content="问", seq=1, status="ok", model_name=None,
        citations=None, create_time="2026-11-20T09:59:00",
    )
    conv = SimpleNamespace(id=5, user_id=9)
    monkeypatch.setattr(ConversationRepository, "get_by_id", AsyncMock(return_value=conv))
    monkeypatch.setattr(
        MessageRepository, "list_by_conversation", AsyncMock(return_value=[legacy, row])
    )

    body = _app(user=SimpleNamespace(id=9)).get("/api/kb/v1/conversations/5/messages")
    assert body.status_code == 200
    assert body.json()[1]["citations"] == [{"index": 1, "chunk_id": 9}]
    # 读侧断了透传，回看历史时那一行就没数：生成中跳秒能看到的数，刷新后就没了
    assert [m["elapsed_ms"] for m in body.json()] == [None, 1234]

    monkeypatch.setattr(
        ConversationRepository, "get_by_id", AsyncMock(return_value=SimpleNamespace(id=5, user_id=11))
    )
    assert _app(user=SimpleNamespace(id=9)).get(
        "/api/kb/v1/conversations/5/messages"
    ).status_code == 403


def test_rename_and_delete(monkeypatch):
    conv = SimpleNamespace(id=5, user_id=9, title="旧", kb_ids=None, message_count=2,
                           last_message_at="2026-11-20T10:00:00", create_time="2026-11-20T09:00:00")
    touch = AsyncMock()
    soft = AsyncMock()
    monkeypatch.setattr(ConversationRepository, "get_by_id", AsyncMock(return_value=conv))
    monkeypatch.setattr(ConversationRepository, "touch", touch)
    monkeypatch.setattr(ConversationRepository, "soft_delete", soft)

    client = _app(user=SimpleNamespace(id=9, username="bob"))
    assert client.patch("/api/kb/v1/conversations/5", json={"title": "新标题"}).status_code == 200
    assert touch.await_args.args == (5,) and touch.await_args.kwargs == {"title": "新标题"}

    assert client.delete("/api/kb/v1/conversations/5").json() == {"detail": "会话已删除"}
    assert soft.await_args.args[0] is conv

    # 空标题进不了业务层：min_length 就地 422
    assert client.patch("/api/kb/v1/conversations/5", json={"title": ""}).status_code == 422
