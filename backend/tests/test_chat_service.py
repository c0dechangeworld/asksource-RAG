"""问答编排服务测试：双轨分流、跨库加权融合、上下文装配、落库收尾。

为什么这些用例值得写：这一层是本次新增的全部"判断"所在——谁的库能查、几路召回怎么合成
一个次序、什么时候必须先提交再花钱。纯 HTTP 与纯 SQL 的部分都各有对端测试兜着。

约定同既有测试：不用 pytest-asyncio，asyncio.run 驱动；仓储/对端全部替身，不连库不联网。
运行（在 backend 目录）：
    python -m pytest tests/test_chat_service.py -v
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest

from api_service.services import chat_service as cs
from api_service.services.chat_service import (
    ChatError,
    ChatService,
    ContextChunk,
    build_context_block,
    build_llm_messages,
    fuse_candidates,
)
from api_service.services.llm_config_service import LlmConfigService
from api_service.services.rerank_config_service import RerankConfigService
from conftest import make_db_session
from common.core import ingest_client
from common.core.config import settings
from common.models.user import User
from common.repositories.chat_repo import ConversationRepository, MessageRepository
from common.repositories.kb_repo import KbChunkRepository, KbDocumentRepository, KnowledgeBaseRepository

# 打补丁前抓住真类：替身内部仍要用它造对象
_REAL_MESSAGE = cs.Message


def _hits(*pairs: tuple[int, int, float]) -> list[dict]:
    """把 (chunk_id, document_id, score) 三元组摊成 vector 服务的响应形态。"""
    return [
        {"chunk_id": c, "document_id": d, "score": s} for c, d, s in pairs
    ]


def _user(uid: int = 7) -> User:
    return User(id=uid, username="alice", email="a@x.com", hashed_password="h", is_active=True)


def _service() -> ChatService:
    """不真发 SQL：本文件的用例只验编排与判断（session 替身见 conftest）。"""
    return ChatService(make_db_session())


def _llm(monkeypatch, **overrides) -> AsyncMock:
    """桩替选用端点（返回体形状与 EndpointConfigService.get_active_endpoint 一致）。"""
    ep = {"id": 1, "label": "主用", "base_url": "https://x/v1", "model": "m1", "api_key": "sk-1"}
    ep.update(overrides)
    mock = AsyncMock(return_value=ep)
    monkeypatch.setattr(LlmConfigService, "get_active_endpoint", mock)
    return mock


def _search(monkeypatch, per_kb: dict[int, list[dict] | Exception]) -> list[int]:
    """按库号给召回结果；值是 Exception 就让这一路失败。返回被调用过的库号序列。"""
    called: list[int] = []

    async def _fake(kb_id: int, query: str, top_k: int | None = None) -> list[dict]:
        called.append(kb_id)
        res = per_kb.get(kb_id)
        if isinstance(res, Exception):
            raise res
        return list(res or [])

    monkeypatch.setattr(ingest_client, "search_kb", _fake)
    monkeypatch.setattr(settings, "vector_service_url", "http://vector-svc:8002")
    return called


def _no_context_rows(monkeypatch) -> None:
    """默认让"取正文"这一跳返回空：只用召回/融合的用例不关心正文，避免碰 AsyncMock 细节。"""
    monkeypatch.setattr(KbChunkRepository, "list_searchable_by_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(KbDocumentRepository, "list", AsyncMock(return_value=[]))


def _chunk_row(cid: int, content: str = "正文", **kw) -> SimpleNamespace:
    return SimpleNamespace(
        id=cid, content=content, section_path=kw.get("section_path"),
        page_start=kw.get("page_start"), page_end=kw.get("page_end"),
    )


@pytest.fixture(autouse=True)
def _rerank_off_by_default(monkeypatch):
    """重排默认关掉：本文件的既有用例全都以"融合序=最终序"为前提写，扩池与重排一跳
    都会改变它们的可见行为；验重排的用例自己在体内覆盖这个桩（后设者生效）。"""
    monkeypatch.setattr(RerankConfigService, "get_active_endpoint", AsyncMock(return_value=None))


# ==================== 跨库加权融合 ====================
def test_fuse_formula_and_order():
    """0.7*库内归一分 + 0.3*名次 RRF：逐项核对分值与次序。"""
    per_kb = [
        (1, _hits((101, 11, 0.03), (102, 12, 0.02), (103, 13, 0.01))),
        (2, _hits((201, 21, 0.9), (202, 22, 0.0))),
    ]
    out = fuse_candidates(per_kb, top_k=10)
    got = {c.chunk_id: c.score for c in out}
    assert got[101] == pytest.approx(0.7 * 1.0 + 0.3 / 61)
    assert got[102] == pytest.approx(0.7 * 0.5 + 0.3 / 62)
    assert got[103] == pytest.approx(0.7 * 0.0 + 0.3 / 63)  # 库内末位归一后只剩名次分
    assert got[201] == pytest.approx(0.7 * 1.0 + 0.3 / 61)
    assert [c.chunk_id for c in out] == [101, 201, 102, 202, 103]


def test_fuse_is_robust_to_cross_kb_score_scale():
    """B 库分数整体大两个量级，也不该因此霸榜：归一化正是为此存在。"""
    per_kb = [
        (1, _hits((1, 10, 0.03), (2, 10, 0.01))),
        (2, _hits((3, 20, 300.0), (4, 20, 0.0))),
    ]
    out = fuse_candidates(per_kb, top_k=10)
    assert [c.chunk_id for c in out] == [1, 3, 2, 4]  # 两库第一名并列，按 chunk_id 定序


def test_fuse_single_hit_kb_degrades_to_full_score():
    """单条候选无法归一（max==min）：统一记 1.0，而不是除 0 或记 0。"""
    out = fuse_candidates([(1, _hits((9, 90, 0.017)))], top_k=10)
    assert out[0].score == pytest.approx(0.7 + 0.3 / 61)


def test_fuse_equal_scores_use_rank_only():
    per_kb = [(1, _hits((5, 50, 0.2), (6, 50, 0.2)))]
    out = fuse_candidates(per_kb, top_k=10)
    assert [c.chunk_id for c in out] == [5, 6]
    assert out[0].score == pytest.approx(0.7 + 0.3 / 61)
    assert out[1].score == pytest.approx(0.7 + 0.3 / 62)


def test_fuse_top_k_truncates_after_merge(monkeypatch):
    monkeypatch.setattr(settings, "retrieval_top_k", 2)
    out = fuse_candidates([(1, _hits((1, 1, 0.9), (2, 1, 0.5))), (2, _hits((3, 3, 0.9)))])
    assert len(out) == 2


def test_fuse_weights_are_configurable():
    """权重来自配置：给成 1/0 就退化成"只看库内归一分"，跨库名次分不再参与。"""
    per_kb = [(1, _hits((1, 10, 1.0), (2, 10, 0.0))), (2, _hits((3, 20, 1.0), (4, 20, 0.0)))]
    out = fuse_candidates(per_kb, score_weight=1.0, rrf_weight=0.0, top_k=10)
    assert [c.score for c in out] == [1.0, 1.0, 0.0, 0.0]


def test_fusion_weight_sum_mismatch_only_warns(caplog):
    """和不为 1 只告警不拒启动：把配置手滑升级成服务起不来是更糟的后果。"""
    with caplog.at_level("WARNING"):
        s = type(settings)(**{**settings.model_dump(), "fusion_score_weight": 0.7, "fusion_rrf_weight": 0.7})
    assert s.fusion_rrf_weight == 0.7
    assert "不为 1" in caplog.text


def test_fuse_missing_fields_raises_502():
    """对端少给字段是契约破了：归类上游错误（502），别按"没查到"静默降级。"""
    with pytest.raises(ChatError) as ei:
        fuse_candidates([(1, [{"chunk_id": 1}])])
    assert ei.value.code == 502


# ==================== Prompt 装配 ====================
def _ctx(cid: int, name: str, **kw) -> ContextChunk:
    return ContextChunk(
        chunk_id=cid, document_id=kw.get("document_id", 1), kb_id=kw.get("kb_id", 1),
        doc_name=name, content=kw.get("content", f"内容{cid}"),
        section_path=kw.get("section_path"), page_start=kw.get("page_start"),
        page_end=kw.get("page_end"), score=0.5,
    )


def test_context_block_numbers_match_citation_index():
    chunks = [
        _ctx(1, "手册.pdf", section_path="第2章 安装", page_start=3, page_end=4),
        _ctx(2, "FAQ.docx"),
    ]
    block = build_context_block(chunks)
    assert block.index("[1] 文档：手册.pdf") < block.index("[2] 文档：FAQ.docx")
    assert "第2章 安装" in block and "页：3-4" in block
    assert _ctx(1, "x").citation(1)["index"] == 1  # 编号由装配处统一给，两边不会错开


def test_llm_messages_layout():
    msgs = build_llm_messages(
        question="怎么重启", history=[("user", "上一问"), ("assistant", "上一答")],
        chunks=[_ctx(1, "运维.pdf")],
    )
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "user"]
    assert "【资料】" in msgs[0]["content"] and "[1] 文档：运维.pdf" in msgs[0]["content"]
    assert msgs[-1]["content"] == "怎么重启"


def test_llm_messages_without_chunks_says_so():
    """没检到资料必须在 system 里明说：否则模型会照旧"依据资料作答"，凭空编。"""
    msgs = build_llm_messages(question="今天天气", history=[], chunks=[])
    assert cs.SYSTEM_NO_CONTEXT in msgs[0]["content"]
    assert len(msgs) == 2


# ==================== 流式帧解析 ====================
async def _collect(lines: list[str]) -> list[tuple[str, str]]:
    async def _gen():
        for line in lines:
            yield line

    return [item async for item in cs._iter_stream_items(_gen())]


def test_iter_stream_items_extracts_content_and_stops_at_done():
    lines = [
        "",
        ": keep-alive",
        'data: {"choices":[{"delta":{"content":"你"}}]}',
        'data: {"choices":[{"delta":{}}]}',
        'data: {"choices":[{"delta":{"content":"好"}}]}',
        "data: [DONE]",
        'data: {"choices":[{"delta":{"content":"不该出现"}}]}',
    ]
    assert asyncio.run(_collect(lines)) == [("content", "你"), ("content", "好")]


def test_iter_stream_items_survives_bad_frame():
    """单帧坏掉只跳过：答案已经生成一半，为一行噪声废掉用户眼前的半段不值。"""
    lines = [
        'data: {坏了',
        'data: {"choices":[{"delta":{"content":"续"}}]}',
    ]
    assert asyncio.run(_collect(lines)) == [("content", "续")]


def test_iter_stream_items_passes_reasoning_out_without_mixing_into_content():
    """思维链原样交出但走自己的 kind：混进正文就再分不清哪些话该进下一轮上下文，
    把 reasoning 当答案直接吐给用户更是事故。"""
    lines = [
        'data: {"choices":[{"delta":{"reasoning_content":"先想想前提"}}]}',
        'data: {"choices":[{"delta":{"reasoning_content":"再核对结论"}}]}',
        'data: {"choices":[{"delta":{"content":"答"}}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
    ]
    assert asyncio.run(_collect(lines)) == [
        ("reasoning", "先想想前提"),
        ("reasoning", "再核对结论"),
        ("content", "答"),
        ("finish", "stop"),
    ]


def test_iter_stream_items_yields_finish_reason_alone():
    """末帧只带 finish_reason 也要交出来：正文为空时它是唯一的诊断线索。"""
    lines = ['data: {"choices":[{"delta":{},"finish_reason":"length"}]}', "data: [DONE]"]
    assert asyncio.run(_collect(lines)) == [("finish", "length")]


# ==================== 游客分支 ====================
def test_guest_rejects_conversation_id(monkeypatch):
    """游客带会话号 = 想读别人的历史（或前端 bug）：400 挡在检索之前。"""
    _llm(monkeypatch)
    _no_context_rows(monkeypatch)
    monkeypatch.setattr(KnowledgeBaseRepository, "list_public", AsyncMock(return_value=[]))
    with pytest.raises(ChatError) as ei:
        asyncio.run(_service().prepare(user=None, content="问", conversation_id=3))
    assert ei.value.code == 400


def test_guest_denied_non_public_kb(monkeypatch):
    """越权与不存在共用一句 detail：分开报就变成让别人拿 403 枚举库号。"""
    _llm(monkeypatch)
    _no_context_rows(monkeypatch)
    monkeypatch.setattr(
        KnowledgeBaseRepository, "list_public", AsyncMock(return_value=[SimpleNamespace(id=2)])
    )
    with pytest.raises(ChatError) as ei:
        asyncio.run(_service().prepare(user=None, content="问", kb_ids=[2, 3]))
    assert ei.value.code == 403 and "未公开" in ei.value.message


def test_guest_scope_is_all_public_when_omitted(monkeypatch):
    called = _search(monkeypatch, {5: [], 6: []})
    _llm(monkeypatch)
    _no_context_rows(monkeypatch)
    monkeypatch.setattr(
        KnowledgeBaseRepository, "list_public",
        AsyncMock(return_value=[SimpleNamespace(id=5), SimpleNamespace(id=6)]),
    )
    turn = asyncio.run(_service().prepare(user=None, content="问"))
    assert sorted(called) == [5, 6]
    assert turn.is_guest and turn.conversation_id is None


def test_guest_writes_nothing(monkeypatch):
    """游客一行都不该写：conversations/messages 落库次数为 0 是本分支的验收线。"""
    _llm(monkeypatch)
    _no_context_rows(monkeypatch)
    _search(monkeypatch, {})
    monkeypatch.setattr(KnowledgeBaseRepository, "list_public", AsyncMock(return_value=[]))
    conv_create, msg_create = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ConversationRepository, "create", conv_create)
    monkeypatch.setattr(MessageRepository, "create", msg_create)

    session = make_db_session()
    turn = asyncio.run(ChatService(session).prepare(user=None, content="问"))

    conv_create.assert_not_called()
    msg_create.assert_not_called()
    session.add.assert_not_called()
    session.commit.assert_not_called()
    assert turn.is_guest


def test_guest_history_window_keeps_tail(monkeypatch):
    """只送最近 chat_context_window 条，且丢的是最旧的（超预算先砍头部）。"""
    _llm(monkeypatch)
    _no_context_rows(monkeypatch)
    _search(monkeypatch, {})
    monkeypatch.setattr(KnowledgeBaseRepository, "list_public", AsyncMock(return_value=[]))
    history = [("user", f"q{i}") for i in range(20)]

    turn = asyncio.run(_service().prepare(user=None, content="本轮", guest_history=history))
    sent = [m["content"] for m in turn.messages if m["role"] != "system"]
    assert sent == [f"q{i}" for i in range(20 - settings.chat_context_window, 20)] + ["本轮"]


def test_guest_finalize_is_noop(monkeypatch):
    _llm(monkeypatch)
    _no_context_rows(monkeypatch)
    monkeypatch.setattr(KnowledgeBaseRepository, "list_public", AsyncMock(return_value=[]))
    turn = asyncio.run(_service().prepare(user=None, content="问"))
    assert asyncio.run(_service().finalize(turn, "ok")) is None


# ==================== 登录分支 ====================
def test_foreign_conversation_403_and_missing_404(monkeypatch):
    _llm(monkeypatch)
    other = SimpleNamespace(id=3, user_id=99, title="t", kb_ids=None)
    monkeypatch.setattr(ConversationRepository, "get_by_id", AsyncMock(return_value=other))
    with pytest.raises(ChatError) as ei:
        asyncio.run(_service().prepare(user=_user(), content="问", conversation_id=3))
    assert ei.value.code == 403

    monkeypatch.setattr(ConversationRepository, "get_by_id", AsyncMock(return_value=None))
    with pytest.raises(ChatError) as ei:
        asyncio.run(_service().prepare(user=_user(), content="问", conversation_id=404))
    assert ei.value.code == 404


def test_question_committed_before_generation(monkeypatch):
    """用户消息必须在花钱之前提交，且历史读在插入之前：两条次序都是刻意的。"""
    _llm(monkeypatch)
    _no_context_rows(monkeypatch)
    _search(monkeypatch, {})
    trace: list[str] = []
    conv = SimpleNamespace(id=3, user_id=7, title="旧标题", kb_ids=None)
    monkeypatch.setattr(ConversationRepository, "get_by_id", AsyncMock(return_value=conv))
    monkeypatch.setattr(
        MessageRepository, "list_by_conversation",
        AsyncMock(side_effect=lambda *a, **k: trace.append("history") or []),
    )
    monkeypatch.setattr(
        MessageRepository, "create", AsyncMock(side_effect=lambda *a, **k: trace.append("insert"))
    )
    session = make_db_session()
    session.commit = AsyncMock(side_effect=lambda *a, **k: trace.append("commit"))
    monkeypatch.setattr(KnowledgeBaseRepository, "list_by_owner", AsyncMock(return_value=[]))

    turn = asyncio.run(ChatService(session).prepare(user=_user(), content="问", conversation_id=3))

    assert trace == ["history", "insert", "commit"]
    assert not turn.is_guest and turn.conversation_id == 3
    # 读历史时带上了窗口上限，送出的上下文里不含刚问的这句
    assert turn.messages[-1]["content"] == "问"


def test_history_window_passed_to_repo(monkeypatch):
    """窗口按 chat_context_window 取尾部：全量拉历史进 prompt 是会撑爆上下文的。"""
    _llm(monkeypatch)
    _no_context_rows(monkeypatch)
    _search(monkeypatch, {})
    monkeypatch.setattr(KnowledgeBaseRepository, "list_by_owner", AsyncMock(return_value=[]))
    conv = SimpleNamespace(id=3, user_id=7, title="t", kb_ids=None)
    monkeypatch.setattr(ConversationRepository, "get_by_id", AsyncMock(return_value=conv))
    rows = [SimpleNamespace(role="assistant", content=f"a{i}") for i in range(3)]
    listing = AsyncMock(return_value=rows)
    monkeypatch.setattr(MessageRepository, "list_by_conversation", listing)

    asyncio.run(_service().prepare(user=_user(), content="问", conversation_id=3))

    assert listing.await_args.kwargs["limit"] == settings.chat_context_window


def test_new_conversation_title_and_scope_snapshot(monkeypatch):
    """首轮：标题取问题前 24 字，kb 范围在建会话时固化（后续轮不换面）。"""
    _llm(monkeypatch)
    _no_context_rows(monkeypatch)
    _search(monkeypatch, {})
    created: list = []

    async def _create(_self, obj):
        created.append(obj)
        obj.id = 42

    monkeypatch.setattr(ConversationRepository, "create", _create)
    monkeypatch.setattr(MessageRepository, "list_by_conversation", AsyncMock(return_value=[]))
    monkeypatch.setattr(MessageRepository, "create", AsyncMock())
    monkeypatch.setattr(MessageRepository, "next_seq", AsyncMock(return_value=1))

    turn = asyncio.run(
        _service().prepare(user=_user(), content="问" * 40, conversation_id=None, kb_ids=[1, 2])
    )

    conv = created[0]
    assert conv.title == "问" * 24 and conv.kb_ids == [1, 2] and conv.user_id == 7
    assert turn.conversation_id == 42


def test_user_scope_rules(monkeypatch):
    """固化集合 > 显式空集合（没得查）> 名下全部库（动态语义，不快照）。"""
    owned = AsyncMock(return_value=[SimpleNamespace(id=8), SimpleNamespace(id=9)])
    monkeypatch.setattr(KnowledgeBaseRepository, "list_by_owner", owned)
    service = _service()

    async def _scope(kb_ids):
        return await service._user_scope(SimpleNamespace(id=1, user_id=7, kb_ids=kb_ids))

    assert asyncio.run(_scope([1, 2])) == [1, 2]
    assert asyncio.run(_scope([])) == []
    assert asyncio.run(_scope(None)) == [8, 9]


def test_missing_llm_endpoint_400(monkeypatch):
    """没配端点必须报在花钱之前：一次 embedding 都不该发出去。"""
    _no_context_rows(monkeypatch)
    called = _search(monkeypatch, {1: _hits((1, 1, 0.9))})
    monkeypatch.setattr(KnowledgeBaseRepository, "list_public", AsyncMock(return_value=[SimpleNamespace(id=1)]))
    monkeypatch.setattr(LlmConfigService, "get_active_endpoint", AsyncMock(return_value=None))
    with pytest.raises(ChatError) as ei:
        asyncio.run(_service().prepare(user=None, content="问"))
    assert ei.value.code == 400 and "LLM 端点" in ei.value.message
    assert called == []  # 卡点在召回之前：没得生成就不先付检索那份钱


# ==================== 召回降级与正文读取 ====================
def test_retrieve_degrades_without_vector_url(monkeypatch):
    """向量服务没配 = 没得查，不是查失败：照常回答，只是没上下文。"""
    _llm(monkeypatch)
    _no_context_rows(monkeypatch)
    monkeypatch.setattr(settings, "vector_service_url", "")
    boom = Mock(side_effect=AssertionError("不该发请求"))
    monkeypatch.setattr(ingest_client, "search_kb", boom)
    monkeypatch.setattr(KnowledgeBaseRepository, "list_public", AsyncMock(return_value=[SimpleNamespace(id=1)]))

    turn = asyncio.run(_service().prepare(user=None, content="问"))
    assert turn.citations == [] and boom.call_count == 0
    # 降级不能只留在日志里：降级后答案看起来与平时一模一样，用户得知道这一轮没依据
    assert len(turn.notices) == 1 and "向量检索服务未配置" in turn.notices[0]


def test_partial_kb_failure_keeps_other_routes(monkeypatch):
    """一路挂了不能废掉整批：剩下的库照常进上下文。"""
    _llm(monkeypatch)
    monkeypatch.setattr(KnowledgeBaseRepository, "list_public",
                        AsyncMock(return_value=[SimpleNamespace(id=1), SimpleNamespace(id=2)]))
    _search(monkeypatch, {
        1: ingest_client.IngestServiceError("对端没起来"),
        2: _hits((20, 200, 0.5)),
    })
    monkeypatch.setattr(KbChunkRepository, "list_searchable_by_ids",
                        AsyncMock(return_value=[_chunk_row(20, "B 库正文")]))
    monkeypatch.setattr(KbDocumentRepository, "list", AsyncMock(return_value=[]))

    turn = asyncio.run(_service().prepare(user=None, content="问"))
    assert [c["chunk_id"] for c in turn.citations] == [20]
    assert "B 库正文" in turn.messages[0]["content"]
    # 部分失败与全失败是两件事：这里答案仍有依据，只是范围小了，口径必须说清 1/2
    assert len(turn.notices) == 1 and "1/2 个知识库检索失败" in turn.notices[0]


def test_all_routes_failed_degrades(monkeypatch):
    _llm(monkeypatch)
    monkeypatch.setattr(KnowledgeBaseRepository, "list_public", AsyncMock(return_value=[SimpleNamespace(id=1)]))
    _search(monkeypatch, {1: ingest_client.IngestServiceError("503")})
    _no_context_rows(monkeypatch)
    turn = asyncio.run(_service().prepare(user=None, content="问"))
    assert turn.citations == [] and cs.SYSTEM_NO_CONTEXT in turn.messages[0]["content"]
    assert len(turn.notices) == 1 and "全部 1 个知识库检索失败" in turn.notices[0]


def test_candidates_without_usable_row_are_dropped(monkeypatch):
    """vector 里有 id 但 MySQL 取不到正文（向量已写、行未落成或已软删）：跳过而不是空块。

    这正是读路径带 `vector_id IS NOT NULL` 之外还要兜的一层——两侧不同事务提交的产物。
    """
    _llm(monkeypatch)
    monkeypatch.setattr(KnowledgeBaseRepository, "list_public",
                        AsyncMock(return_value=[SimpleNamespace(id=1)]))
    _search(monkeypatch, {1: _hits((11, 100, 0.9), (12, 100, 0.8), (13, 101, 0.7))})
    monkeypatch.setattr(KbChunkRepository, "list_searchable_by_ids",
                        AsyncMock(return_value=[_chunk_row(11, "甲"), _chunk_row(13, "丙")]))
    monkeypatch.setattr(KbDocumentRepository, "list",
                        AsyncMock(return_value=[SimpleNamespace(id=100, name="甲文档.pdf")]))

    chunks, notices = asyncio.run(_service()._build_context([1], "问"))

    assert [c.chunk_id for c in chunks] == [11, 13]  # 融合次序保持，缺正文的 12 掉队
    assert chunks[0].doc_name == "甲文档.pdf"
    assert chunks[1].doc_name == "未知文档"  # 文档行也没了也不影响正文进上下文
    assert notices == []  # 仍有依据可引，不该再叠一句降级给用户看


def test_context_rows_are_requested_by_id(monkeypatch):
    """取正文必须走带 vector_id 过滤的那个方法（点名读路径义务，防止后来人换回 list_by_ids）。"""
    listing = AsyncMock(return_value=[])
    monkeypatch.setattr(KbChunkRepository, "list_searchable_by_ids", listing)

    asyncio.run(_service()._load_context([cs.Candidate(chunk_id=7, document_id=70, kb_id=1, score=1.0)]))

    assert listing.await_args.args == ([7],)  # 给的是候选 id 清单，不是 ORM 对象


def test_no_kb_selected_says_so(monkeypatch):
    """空范围要说"没选库"，不能说"没查到"：这两句在用户那里是完全不同的两件事。"""
    _no_context_rows(monkeypatch)
    boom = Mock(side_effect=AssertionError("不该发请求"))
    monkeypatch.setattr(ingest_client, "search_kb", boom)

    chunks, notices = asyncio.run(_service()._build_context([], "问"))

    assert chunks == [] and boom.call_count == 0
    assert len(notices) == 1 and "未选择知识库" in notices[0]


def test_no_hits_does_not_blame_the_routes(monkeypatch):
    """一跳都没坏却没命中：只能说"未检索到"，不能顺带指控检索服务。"""
    _search(monkeypatch, {1: []})
    _no_context_rows(monkeypatch)

    chunks, notices = asyncio.run(_service()._build_context([1], "问"))

    assert chunks == []
    assert len(notices) == 1 and "未检索到" in notices[0]


def test_hits_without_any_usable_row_are_reported(monkeypatch):
    """召回有候选、正文一行取不到（两侧不同事务的缝隙）：不能静默当成"没查到"。"""
    _search(monkeypatch, {1: _hits((11, 100, 0.9), (12, 101, 0.8))})
    monkeypatch.setattr(KbChunkRepository, "list_searchable_by_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(KbDocumentRepository, "list", AsyncMock(return_value=[]))

    chunks, notices = asyncio.run(_service()._build_context([1], "问"))

    assert chunks == []
    assert len(notices) == 1 and "无可用正文" in notices[0]


# ==================== 重排序（精排层） ====================
def _enable_rerank(monkeypatch, **ep_kw) -> None:
    """覆盖掉文件级的默认关：验重排的用例自己把选用端点桩成有值。"""
    ep = {"id": "r1", "label": "重排", "base_url": "https://r/v1",
          "model": "bge-reranker", "api_key": "sk-r"}
    ep.update(ep_kw)
    monkeypatch.setattr(RerankConfigService, "get_active_endpoint", AsyncMock(return_value=ep))


def _fake_post(monkeypatch, resp: httpx.Response | None = None, exc: Exception | None = None) -> dict:
    """把重排那一跳的 HTTP 换成替身，记下真正发出的请求体；resp/exc 二选一。"""
    seen: dict = {}

    async def _post(_self, url, *, json, headers):
        seen["url"] = url
        seen["body"] = json
        seen["headers"] = headers
        if exc is not None:
            raise exc
        assert resp is not None, "用例没给响应也没给异常，不该真发请求"
        return resp

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    return seen


def _two_hit_env(monkeypatch) -> None:
    """两路命中 + 正文齐全：重排用例的公共底座（len>1 才会真发那一跳）。"""
    _search(monkeypatch, {1: _hits((11, 100, 0.9), (12, 100, 0.8))})
    monkeypatch.setattr(
        KbChunkRepository, "list_searchable_by_ids",
        AsyncMock(return_value=[_chunk_row(11, "甲"), _chunk_row(12, "乙")]),
    )
    monkeypatch.setattr(KbDocumentRepository, "list", AsyncMock(return_value=[]))


def test_rerank_skipped_when_endpoint_absent(monkeypatch):
    """没配端点 = 这层不存在：不发 HTTP、不扩池、次序与 score 都是融合原样。"""
    _two_hit_env(monkeypatch)
    boom = Mock(side_effect=AssertionError("不该发请求"))
    monkeypatch.setattr(httpx.AsyncClient, "post", boom)

    chunks, notices = asyncio.run(_service()._build_context([1], "问"))

    assert boom.call_count == 0 and notices == []
    assert [c.chunk_id for c in chunks] == [11, 12]


def test_rerank_reorders_and_rewrites_scores(monkeypatch):
    """成功重排：请求体形状、按 relevance_score 换序、score 改写给 citations。"""
    _enable_rerank(monkeypatch)
    _two_hit_env(monkeypatch)
    seen = _fake_post(monkeypatch, resp=httpx.Response(200, json={"results": [
        {"index": 1, "relevance_score": 0.95},
        {"index": 0, "relevance_score": 0.01},
    ]}))

    chunks, notices = asyncio.run(_service()._build_context([1], "问"))

    assert seen["url"] == "https://r/v1/rerank"
    assert seen["body"] == {"query": "问", "documents": ["甲", "乙"], "top_n": 2, "model": "bge-reranker"}
    assert seen["headers"]["Authorization"] == "Bearer sk-r"
    assert [c.chunk_id for c in chunks] == [12, 11]  # 上游说 12 更相关，融合序让位
    assert chunks[0].score == pytest.approx(0.95)  # score 换轨到重排分
    assert notices == []


def test_rerank_omits_model_key_when_not_configured(monkeypatch):
    """端点没填 model 就不带这个键：与配置域其余请求同规（自建服务常不收）。"""
    _enable_rerank(monkeypatch, model="")
    _two_hit_env(monkeypatch)
    seen = _fake_post(monkeypatch, resp=httpx.Response(200, json={"results": [
        {"index": 0, "relevance_score": 0.9},
        {"index": 1, "relevance_score": 0.1},
    ]}))

    asyncio.run(_service()._build_context([1], "问"))

    assert "model" not in seen["body"]


def test_rerank_pool_expands_then_final_truncation(monkeypatch):
    """扩池在融合截取（给重排留可挑的余地），收口在重排之后（进 prompt 仍是 top_k 条）。"""
    monkeypatch.setattr(settings, "retrieval_top_k", 1)
    monkeypatch.setattr(settings, "rerank_candidate_n", 3)
    _enable_rerank(monkeypatch)
    _search(monkeypatch, {1: _hits(
        (11, 100, 0.9), (12, 100, 0.8), (13, 101, 0.7), (14, 101, 0.6), (15, 102, 0.5))})
    monkeypatch.setattr(
        KbChunkRepository, "list_searchable_by_ids",
        AsyncMock(return_value=[_chunk_row(11, "甲"), _chunk_row(12, "乙"), _chunk_row(13, "丙")]),
    )
    monkeypatch.setattr(KbDocumentRepository, "list", AsyncMock(return_value=[]))
    seen = _fake_post(monkeypatch, resp=httpx.Response(200, json={"results": [
        {"index": 2, "relevance_score": 0.9},
        {"index": 1, "relevance_score": 0.5},
        {"index": 0, "relevance_score": 0.1},
    ]}))

    chunks, _ = asyncio.run(_service()._build_context([1], "问"))

    assert seen["body"]["documents"] == ["甲", "乙", "丙"]  # 池=3：5 路命中只带了融合头三名
    assert [c.chunk_id for c in chunks] == [13]  # 倒序重排后再截回 top_k=1


@pytest.mark.parametrize("failure", [
    httpx.ConnectError("连接重置"),
    httpx.Response(500, text="busy"),
])
def test_rerank_failure_falls_back_to_fusion_order(monkeypatch, failure):
    """网络错与 5xx 同路：回退融合序 + 一句降级说明，而不是把整轮问答拦下来。"""
    _enable_rerank(monkeypatch)
    _two_hit_env(monkeypatch)
    _fake_post(
        monkeypatch,
        exc=failure if isinstance(failure, Exception) else None,
        resp=None if isinstance(failure, Exception) else failure,
    )

    chunks, notices = asyncio.run(_service()._build_context([1], "问"))

    assert [c.chunk_id for c in chunks] == [11, 12]  # 融合序原样，回退不是乱序
    assert chunks[0].score == pytest.approx(0.7 + 0.3 / 61)  # 降级时 score 仍是融合分
    assert len(notices) == 1 and "重排序" in notices[0] and "融合排序" in notices[0]


@pytest.mark.parametrize("body", [
    {},  # 没有 results
    {"results": [{"index": 0, "relevance_score": 0.9}]},  # 少给一条：有位次没被说过
    {"results": [{"index": 5, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.1}]},  # 越界
    {"results": [{"index": 0, "relevance_score": "很高"}, {"index": 1, "relevance_score": 0.1}]},  # 非数值
])
def test_rerank_bad_shape_falls_back(monkeypatch, body):
    """形状不对与服务挂了同罪：拿残缺/越界的次序当最终次序比回退更糟。"""
    _enable_rerank(monkeypatch)
    _two_hit_env(monkeypatch)
    _fake_post(monkeypatch, resp=httpx.Response(200, json=body))

    chunks, notices = asyncio.run(_service()._build_context([1], "问"))

    assert [c.chunk_id for c in chunks] == [11, 12]
    assert len(notices) == 1 and "重排序" in notices[0]


def test_single_chunk_skips_the_rerank_hop(monkeypatch):
    """只有一条候选时省那一跳：无可重排，也免得上游对单文档请求的行为抖动次序。"""
    _enable_rerank(monkeypatch)
    _search(monkeypatch, {1: _hits((11, 100, 0.9))})
    monkeypatch.setattr(KbChunkRepository, "list_searchable_by_ids", AsyncMock(return_value=[_chunk_row(11, "甲")]))
    monkeypatch.setattr(KbDocumentRepository, "list", AsyncMock(return_value=[]))
    boom = Mock(side_effect=AssertionError("不该发请求"))
    monkeypatch.setattr(httpx.AsyncClient, "post", boom)

    chunks, notices = asyncio.run(_service()._build_context([1], "问"))

    assert boom.call_count == 0 and notices == []
    assert [c.chunk_id for c in chunks] == [11]


# ==================== 生成：退避判据、瞬时故障重试与白卷诊断 ====================
def _drive_llm_events(monkeypatch, script: list[list]) -> dict[str, int]:
    """把"一跳"换成脚本：script[i] 是第 i+1 次要吐的条目，元素为 Exception 就在那一帧抛出。

    只偷换 `_llm_events`（与上游真正说话的那一跳）而不偷换 `httpx`：重试环、进度帧与
    已出正文的判定都留在被测代码里：替换得越深，被测的就越不是这段逻辑。
    """
    state = {"n": 0}

    async def _fake(_self, _turn, _client):
        i = state["n"]
        state["n"] += 1
        if i >= len(script):
            raise AssertionError("重试轮数超出脚本预期")
        for item in script[i]:
            if isinstance(item, Exception):
                raise item
            yield item

    monkeypatch.setattr(ChatService, "_llm_events", _fake)
    return state


async def _drive_stream(turn) -> list[tuple[str, str]]:
    return [item async for item in _service().stream_turn(turn)]


def _collect_stream(turn) -> list[tuple[str, str]]:
    return asyncio.run(_drive_stream(turn))


def _fast_retry(monkeypatch, attempts: int = 3) -> None:
    """把退避时长抹成 0：用例只验判据与次序，不等真睡眠。"""
    monkeypatch.setattr(settings, "llm_retry_max_attempts", attempts)
    monkeypatch.setattr(settings, "llm_retry_base_delay", 0.0)


def test_retry_backoff_table():
    """退避表逐项钉死：瞬时码有值且指数封顶，鉴权/配置码与未预期异常一律不重试。"""
    assert cs._retry_delay(1, httpx.ConnectError("x")) == settings.llm_retry_base_delay
    assert cs._retry_delay(3, httpx.ConnectError("x")) == min(
        settings.llm_retry_base_delay * 4, settings.llm_retry_max_delay
    )
    after = cs._retry_delay(1, cs.LlmUpstreamError("限流", status_code=429, retry_after=0.5))
    assert after == min(0.5, settings.llm_retry_max_delay)  # 上游明说了就听它的
    assert cs._retry_delay(
        1, cs.LlmUpstreamError("限流", status_code=429, retry_after=10 ** 6)
    ) == settings.llm_retry_max_delay  # 但不允许它把这一轮挂死
    for code in (401, 403, 404):
        assert cs._retry_delay(1, cs.LlmUpstreamError("错", status_code=code)) is None
    assert cs._retry_delay(1, ValueError("未预期")) is None


def test_retry_after_accepts_only_numeric_form():
    """HTTP-date 形态不解析：解错时间比退回默认退避更糟。"""
    assert cs._retry_after_seconds(httpx.Response(429, headers={"Retry-After": "7"})) == 7.0
    assert cs._retry_after_seconds(
        httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
    ) is None
    assert cs._retry_after_seconds(httpx.Response(429, headers={"Retry-After": "-2"})) is None
    assert cs._retry_after_seconds(httpx.Response(429)) is None


def test_transient_failure_retries_before_first_token(monkeypatch):
    """一个 token 都没出时才重试：进度先报出去，用户看到的不是卡死而是"在重试"。"""
    _fast_retry(monkeypatch)
    calls = _drive_llm_events(monkeypatch, [[httpx.ConnectError("连接重置")], [("content", "答")]])

    items = _collect_stream(_user_turn())

    assert [kind for kind, _ in items] == ["status", "delta"]
    assert "重试" in items[0][1] and "2/3" in items[0][1]
    assert calls["n"] == 2


def test_retry_gives_up_when_attempts_exhausted(monkeypatch):
    """耗尽次数的口径要写明"重试过"：不然用户以为根本没试。"""
    _fast_retry(monkeypatch, attempts=2)
    calls = _drive_llm_events(monkeypatch, [[httpx.ConnectError("重置")], [httpx.ReadError("重置")]])

    with pytest.raises(ChatError) as ei:
        _collect_stream(_user_turn())

    assert calls["n"] == 2 and ei.value.code == 502
    assert "已重试 1 次" in ei.value.message


def test_auth_failure_is_not_retried(monkeypatch):
    """密钥填错时重试三次只是把十几秒"重试中"糊在一个永远不通的配置上。"""
    _fast_retry(monkeypatch)
    calls = _drive_llm_events(monkeypatch, [
        [cs.LlmUpstreamError("生成失败（HTTP 401）：bad key", status_code=401)]
    ])

    with pytest.raises(ChatError) as ei:
        _collect_stream(_user_turn())

    assert calls["n"] == 1 and "已重试" not in ei.value.message


def test_partial_answer_is_never_retried(monkeypatch):
    """已经开口就不能重说一遍：半途重发让用户看到重复段落，那比一次失败更难解释。"""
    _fast_retry(monkeypatch)
    calls = _drive_llm_events(monkeypatch, [[("content", "半"), httpx.ReadError("断了")]])
    turn = _user_turn()

    with pytest.raises(ChatError) as ei:
        _collect_stream(turn)

    assert calls["n"] == 1  # 本该重试的也强制收敛为失败
    assert turn.partial_text == "半"  # 已付账的正文得留给 finalize
    assert "不重试" in ei.value.message and "落库" in ei.value.message


def test_reasoning_frames_stream_out_and_accumulate(monkeypatch):
    """思维链逐帧流给前端（思考区实时展开），同时攒进 turn 等着落库。

    旧行为是"只报一次 status、内容丢掉"：一次性"模型思考中…"已没有存在理由，
    真正的思考内容本身就是最好的进度条。
    """
    _drive_llm_events(monkeypatch, [
        [("reasoning", "先想"), ("reasoning", "再核"), ("content", "答"), ("finish", "stop")]
    ])
    # 思维链话题都得先把开关打开：默认关闭时这一层按定稿直接把草稿丢掉
    turn = _user_turn(enable_thinking=True)

    assert _collect_stream(turn) == [
        ("reasoning", "先想"),
        ("reasoning", "再核"),
        ("delta", "答"),
    ]
    assert turn.partial_reasoning == "先想再核"  # 与正文分账：上行上下文只能拿到正文
    assert turn.partial_text == "答"


def test_retry_drops_the_discarded_attempt_reasoning(monkeypatch):
    """重发就是从头再想一遍：上一跳那半截草稿不能跟新的思考过程拼在同一段里。"""
    _fast_retry(monkeypatch)
    _drive_llm_events(monkeypatch, [
        [("reasoning", "旧草稿"), httpx.ReadError("断了")],
        [("reasoning", "新草稿"), ("content", "答")],
    ])
    turn = _user_turn(enable_thinking=True)

    items = _collect_stream(turn)

    assert [kind for kind, _ in items] == ["reasoning", "status", "reasoning", "delta"]
    assert turn.partial_reasoning == "新草稿"


def test_partial_reasoning_survives_a_break(monkeypatch):
    """思考收了一半就断：已付 token 的那半段也得留在 turn 里，不能只留正文那份账。"""
    _fast_retry(monkeypatch, attempts=1)  # 只给一次尝试：这里验的不是重试口径
    _drive_llm_events(monkeypatch, [[("reasoning", "想了一半"), httpx.ReadError("断了")]])
    turn = _user_turn(enable_thinking=True)

    with pytest.raises(ChatError):
        _collect_stream(turn)

    assert turn.partial_reasoning == "想了一半"


# ==================== 深度思考开关 ====================
def test_disabled_thinking_drops_reasoning_frames(monkeypatch):
    """关掉开关时上游还在吐草稿（无视 enable_thinking 的上游）：既不出流也不落账。

    这一句 continue 是"开关就得真能关掉"的兑现：不留账，finalize 就写 NULL，
    回看时也就没有那个可折叠思考区。
    """
    _drive_llm_events(monkeypatch, [
        [("reasoning", "不该看见"), ("content", "答"), ("finish", "stop")]
    ])
    turn = _user_turn(enable_thinking=False)

    assert _collect_stream(turn) == [("delta", "答")]
    assert turn.partial_reasoning == ""


def test_enabled_thinking_keeps_reasoning_frames(monkeypatch):
    """打开时的对外行为与改造前逐字一致：本轮只多了上游那个字段与关闭时的一道拦截。"""
    _drive_llm_events(monkeypatch, [[("reasoning", "想一想"), ("content", "答")]])
    turn = _user_turn(enable_thinking=True)

    assert _collect_stream(turn) == [("reasoning", "想一想"), ("delta", "答")]
    assert turn.partial_reasoning == "想一想"


class _RecordingStream:
    """既当 client.stream(...) 返回的异步上下文管理器，又把真正发出去的请求体记下来。"""

    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self.body: dict | None = None

    def stream(self, method: str, url: str, *, json: dict, headers: dict):
        self.body = json
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    def status_code(self) -> int:
        return 200

    async def aiter_lines(self):
        for line in self._lines:
            yield line


def test_llm_request_body_always_carries_enable_thinking():
    """请求体**无条件**带这个键，而不是 false 时省掉：实测不发时上游默认就在思考。"""
    lines = ['data: {"choices":[{"delta":{"content":"答"}}]}', "data: [DONE]"]

    async def _body(flag: bool) -> dict:
        rec = _RecordingStream(lines)
        turn = _user_turn(enable_thinking=flag, llm={"base_url": "https://x/v1"})
        async for _ in _service()._llm_events(turn, rec):  # type: ignore[arg-type]
            pass
        assert rec.body is not None
        return rec.body

    off, on = asyncio.run(_body(False)), asyncio.run(_body(True))
    assert (off["enable_thinking"], on["enable_thinking"]) == (False, True)
    assert off["stream"] is True  # 带值不影响另外两个既有字段


def test_prepare_puts_enable_thinking_on_the_turn(monkeypatch):
    """两条轨都得把开关写进 Turn：漏一条，那条轨就永远关不掉思考。"""
    _llm(monkeypatch)
    _no_context_rows(monkeypatch)
    _search(monkeypatch, {})
    monkeypatch.setattr(KnowledgeBaseRepository, "list_public", AsyncMock(return_value=[]))
    monkeypatch.setattr(KnowledgeBaseRepository, "list_by_owner", AsyncMock(return_value=[]))
    conv = SimpleNamespace(id=3, user_id=7, title="t", kb_ids=None)
    monkeypatch.setattr(ConversationRepository, "get_by_id", AsyncMock(return_value=conv))
    monkeypatch.setattr(MessageRepository, "list_by_conversation", AsyncMock(return_value=[]))
    monkeypatch.setattr(MessageRepository, "next_seq", AsyncMock(return_value=1))
    monkeypatch.setattr(MessageRepository, "create", AsyncMock())

    def _flag(**kw) -> bool:
        user = kw.pop("user", None)
        turn = asyncio.run(_service().prepare(user=user, content="问", **kw))
        return turn.enable_thinking

    assert _flag() is False  # 不传 = 默认关
    assert _flag(enable_thinking=True) is True
    assert _flag(user=_user(), conversation_id=3, enable_thinking=True) is True


@pytest.mark.parametrize(
    ("script", "keyword"),
    [
        ([("finish", "length")], "思考型模型"),
        ([("finish", "content_filter")], "内容安全"),
        ([("reasoning", "想了半天")], "OpenAI 兼容"),
    ],
)
def test_empty_answer_raises_diagnosis(monkeypatch, script, keyword):
    """流正常结束却一个正文都没有：给原因，不交白卷也不静默收尾。"""
    _drive_llm_events(monkeypatch, [script])

    with pytest.raises(ChatError) as ei:
        _collect_stream(_user_turn())

    assert ei.value.code == 502 and keyword in ei.value.message


def test_complete_keeps_text_and_drops_progress(monkeypatch):
    """一次性应答里进度没有去处：重试照常发生，只是不外传。"""
    _fast_retry(monkeypatch)
    _drive_llm_events(monkeypatch, [[httpx.ConnectError("重置")], [("content", "答")]])

    assert asyncio.run(_service().complete(_user_turn())) == "答"


# ==================== 收尾落库 ====================
def _capturing_session(monkeypatch) -> list[MagicMock]:
    """把 finalize 用的独立 session 换成替身（patch 本模块的名字，不是源头模块）。"""
    made: list[MagicMock] = []

    def _factory():
        s = make_db_session()
        # 真库里 flush 会回填自增 id；替身也得给一个，否则 finalize 的 int(row.id) 拿不到值
        s.add.side_effect = lambda obj: setattr(obj, "id", 555)
        made.append(s)

        class _Ctx:
            async def __aenter__(_self):
                return s

            async def __aexit__(_self, *exc):
                return False

        return _Ctx()

    monkeypatch.setattr(cs, "AsyncSessionLocal", _factory)
    return made


def _user_turn(**kw) -> cs.Turn:
    base = dict(
        is_guest=False, conversation_id=3, title="t", user_id=7, user_name="alice",
        model_name="m1", messages=[], citations=[], llm={},
    )
    base.update(kw)
    return cs.Turn(**base)


def test_finalize_writes_assistant_row_and_touches_conversation(monkeypatch):
    made = _capturing_session(monkeypatch)
    monkeypatch.setattr(MessageRepository, "next_seq", AsyncMock(return_value=2))
    touch = AsyncMock()
    monkeypatch.setattr(ConversationRepository, "touch", touch)
    turn = _user_turn(citations=[{"index": 1, "chunk_id": 9}])
    turn.buffer.append("半分")
    turn.buffer.append("答案")
    turn.reasoning.append("先翻了下手册")

    message_id = asyncio.run(_service().finalize(turn, "ok", elapsed_ms=1234))

    session = made[0]
    row = session.add.call_args.args[0]
    assert isinstance(row, _REAL_MESSAGE)
    assert (row.role, row.content, row.seq, row.status) == ("assistant", "半分答案", 2, "ok")
    assert row.citations == [{"index": 1, "chunk_id": 9}] and row.model_name == "m1"
    # 思维链单独一列而不是拼进正文：拼进去就分不清哪些话该送回下一轮上下文
    assert row.reasoning == "先翻了下手册"
    assert (row.create_user_id, row.create_by) == (7, "alice")  # 审计列非空，必须显式给
    # 耗时是调用方（路由入口起表）算好传下来的：服务层自己起表会漏掉 prepare 那一段
    assert row.elapsed_ms == 1234
    session.commit.assert_awaited_once()
    touch.assert_awaited_once_with(3, bump_count=2)  # 一轮 = user + assistant 两行
    assert message_id == 555  # 新行的 id 要回给调用方（SSE 的 done 事件带它）


def test_finalize_empty_text_still_leaves_a_row(monkeypatch):
    """一个字没产出也要落行：会话里得能看到"这一轮问过了但没答上"。"""
    made = _capturing_session(monkeypatch)
    monkeypatch.setattr(MessageRepository, "next_seq", AsyncMock(return_value=1))
    monkeypatch.setattr(ConversationRepository, "touch", AsyncMock())
    asyncio.run(_service().finalize(_user_turn(), "failed"))
    assert made[0].add.call_args.args[0].status == "failed"


def test_finalize_without_reasoning_stores_null(monkeypatch):
    """非思考模型一帧 reasoning 都没吐：落 NULL 而不是空串，前端凭这个字段就能决定
    要不要渲染折叠区，不必自己再判一次空。"""
    made = _capturing_session(monkeypatch)
    monkeypatch.setattr(MessageRepository, "next_seq", AsyncMock(return_value=2))
    monkeypatch.setattr(ConversationRepository, "touch", AsyncMock())
    turn = _user_turn()
    turn.buffer.append("答")

    asyncio.run(_service().finalize(turn, "ok"))

    assert made[0].add.call_args.args[0].reasoning is None


def test_finalize_without_elapsed_stays_null(monkeypatch):
    """没给耗时就是 NULL，不能补 0：0 会被前端读成"瞬间答完"，NULL 才是"没记过"。"""
    made = _capturing_session(monkeypatch)
    monkeypatch.setattr(MessageRepository, "next_seq", AsyncMock(return_value=2))
    monkeypatch.setattr(ConversationRepository, "touch", AsyncMock())
    turn = _user_turn()
    turn.buffer.append("答")

    asyncio.run(_service().finalize(turn, "ok"))

    assert made[0].add.call_args.args[0].elapsed_ms is None


def test_finalize_is_idempotent(monkeypatch):
    """三条退出路径都可能碰到收尾：第二次必须是空转，否则会落两行 assistant。"""
    made = _capturing_session(monkeypatch)
    monkeypatch.setattr(MessageRepository, "next_seq", AsyncMock(return_value=1))
    monkeypatch.setattr(ConversationRepository, "touch", AsyncMock())
    service = _service()
    turn = _user_turn()
    asyncio.run(service.finalize(turn, "ok"))
    assert asyncio.run(service.finalize(turn, "interrupted")) is None
    assert len(made) == 1


def test_finalize_guest_never_opens_session(monkeypatch):
    made = _capturing_session(monkeypatch)
    turn = cs.Turn(is_guest=True, conversation_id=None, title=None, user_id=None, user_name=None,
                   model_name=None, messages=[], citations=[], llm={})
    assert asyncio.run(_service().finalize(turn, "ok")) is None
    assert made == []


# ==================== 会话管理 ====================
def test_list_messages_checks_ownership(monkeypatch):
    other = SimpleNamespace(id=3, user_id=99)
    monkeypatch.setattr(ConversationRepository, "get_by_id", AsyncMock(return_value=other))
    with pytest.raises(ChatError) as ei:
        asyncio.run(_service().list_messages(user=_user(), conversation_id=3))
    assert ei.value.code == 403


def test_rename_does_not_bump_activity(monkeypatch):
    """重命名不得刷新 last_message_at：否则改个标题就把旧会话顶到列表最前。"""
    conv = SimpleNamespace(id=3, user_id=7, title="旧")
    monkeypatch.setattr(ConversationRepository, "get_by_id", AsyncMock(return_value=conv))
    touch = AsyncMock()
    monkeypatch.setattr(ConversationRepository, "touch", touch)
    session = make_db_session()
    asyncio.run(ChatService(session).rename(user=_user(), conversation_id=3, title="  新标题  "))
    touch.assert_awaited_once_with(3, title="新标题")
    session.commit.assert_awaited_once()


def test_delete_soft_deletes_only_conversation(monkeypatch):
    """软删只动会话行：消息行不逐条刷，恢复与性能都更划算。"""
    conv = SimpleNamespace(id=3, user_id=7)
    get = AsyncMock(return_value=conv)
    monkeypatch.setattr(ConversationRepository, "get_by_id", get)
    soft = AsyncMock(side_effect=lambda obj: setattr(obj, "del_flag", 1))
    monkeypatch.setattr(ConversationRepository, "soft_delete", soft)
    msg_soft = AsyncMock()
    monkeypatch.setattr(MessageRepository, "soft_delete", msg_soft)

    asyncio.run(_service().delete(user=_user(), conversation_id=3))

    assert conv.del_flag == 1 and (conv.update_user_id, conv.update_by) == (7, "alice")
    msg_soft.assert_not_called()
