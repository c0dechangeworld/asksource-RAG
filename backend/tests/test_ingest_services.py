"""跨服务契约测试：触发客户端（发送侧）与内部鉴权/服务装配（接收侧）。

为什么单独成一个文件：这两半是**拆分新引入的失败面**——上一版摄取全在一个进程里，
不存在"对端没醒""凭据没带""复位扫到别人家作业"这些问题。用例就围着三条契约转：
1. URL 与路径必须与 chunk_service/routes.py、vector_service/routes.py 同源（改一边必须改另一边）；
2. 失败必须显式：触发丢了就没人再推那篇文档，静默的后果是"文档莫名停在 chunked"；
3. 复位只扫自己那段：拿全集去复位就是把对端正在跑的作业打成 failed。

约定同既有测试：不用 pytest-asyncio，asyncio.run 驱动。
接收侧另外涵盖了 vector 的混合召回端点（本服务唯一的读路径）：它的降级、鉴权与错误码归类。
运行（在 backend 目录）：
    python -m pytest tests/test_ingest_services.py -v
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from api_service.routes import knowledge as knowledge_routes
from common.core import ingest_client, service_app
from common.core.config import settings
from common.core.internal_auth import INTERNAL_TOKEN_HEADER, require_internal_token
from common.core import ingest_contract as contract
from api_service import tasks as kb_vector

# 打补丁前抓住真类：替身内部仍要用它造 client，只是把传输层换成 MockTransport
_REAL_ASYNC_CLIENT = httpx.AsyncClient


@pytest.fixture
def sent(monkeypatch):
    """把 ingest_client 新建的 AsyncClient 换成走 MockTransport 的替身。

    sent["handler"] 改对端响应（也可抛异常模拟连不上）；sent["requests"] 是发出去的请求；
    sent["kwargs"] 是造 client 时的参数（用来验 timeout 这类构造期契约）。
    """
    box: dict = {
        "handler": lambda request: httpx.Response(202, json={"ok": True}),
        "requests": [],
        "kwargs": [],
    }

    def _handler(request):
        box["requests"].append(request)
        return box["handler"](request)

    def _factory(**kwargs):
        box["kwargs"].append(kwargs)
        kwargs.pop("transport", None)
        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _factory)
    return box


def _configure(monkeypatch, *, chunk="http://chunk-svc:8001", vector="http://vector-svc:8002", token=""):
    """三个新配置项一起给默认值：默认"两个下游都已配好、没设凭据"。"""
    monkeypatch.setattr(settings, "chunk_service_url", chunk)
    monkeypatch.setattr(settings, "vector_service_url", vector)
    monkeypatch.setattr(settings, "internal_api_token", token)


# ==================== 发送侧：路径与上游同源 ====================
def test_trigger_chunk_path_and_method(sent, monkeypatch):
    _configure(monkeypatch, chunk="http://chunk-svc:8001/")  # 带尾斜杠：拼接不该产出双斜杠

    asyncio.run(ingest_client.trigger_chunk(7))

    req = sent["requests"][0]
    assert req.method == "POST"
    assert str(req.url) == "http://chunk-svc:8001/chunk/v1/documents/7/process"
    assert req.content == b""  # 只传 ID：切片正文在 MySQL，跨进程再搬一遍等于把内存问题搬去对端


def test_trigger_vector_carries_purge_flag(sent, monkeypatch):
    """purge 是跨进程契约里唯一带语义的参数：重切=True、续跑=False，传反了会销毁已付账批次。"""
    _configure(monkeypatch)

    asyncio.run(ingest_client.trigger_vector(7, True))
    asyncio.run(ingest_client.trigger_vector(7, False))

    assert [str(r.url) for r in sent["requests"]] == [
        "http://vector-svc:8002/vector/v1/documents/7/embed"
    ] * 2
    assert [json.loads(r.content) for r in sent["requests"]] == [
        {"purge_vectors": True},
        {"purge_vectors": False},
    ]


def test_internal_token_header_sent_when_configured(sent, monkeypatch):
    _configure(monkeypatch, token="s3cr3t")

    asyncio.run(ingest_client.trigger_chunk(1))

    assert sent["requests"][0].headers[INTERNAL_TOKEN_HEADER] == "s3cr3t"


def test_no_header_when_token_unset(sent, monkeypatch):
    """本地零配置开发：没密钥就不发空头，发了反而让对端以为"该校验但你没带"。"""
    _configure(monkeypatch, token="")

    asyncio.run(ingest_client.trigger_chunk(1))

    assert INTERNAL_TOKEN_HEADER not in sent["requests"][0].headers


def test_timeout_configured(sent, monkeypatch):
    """触发是 fire-and-forget，但连接本身仍要有时限：不能把上游挂死在对端慢响应上。"""
    _configure(monkeypatch)
    monkeypatch.setattr(settings, "internal_call_timeout_seconds", 3.5)

    asyncio.run(ingest_client.trigger_chunk(1))

    assert sent["kwargs"][0]["timeout"].read == 3.5


# ==================== 发送侧：失败一律显式 ====================
def test_non_2xx_raises_with_status_and_detail(sent, monkeypatch):
    _configure(monkeypatch)
    sent["handler"] = lambda request: httpx.Response(422, text="字段缺失")

    with pytest.raises(ingest_client.IngestServiceError) as ei:
        asyncio.run(ingest_client.trigger_vector(1, True))

    assert "422" in str(ei.value) and "字段缺失" in str(ei.value)


def test_error_detail_is_truncated(sent, monkeypatch):
    """对端 500 很可能回一整页 HTML：摘要要截断，否则塞爆 error_message(512) 还看不清重点。"""
    _configure(monkeypatch)
    sent["handler"] = lambda request: httpx.Response(500, text="x" * 5000)

    with pytest.raises(ingest_client.IngestServiceError) as ei:
        asyncio.run(ingest_client.trigger_chunk(1))

    assert len(str(ei.value)) < 400


def test_connection_error_wrapped_as_same_type(sent, monkeypatch):
    """对端没起来是这里最常见的形态：也转成同一种异常，调用方只认 IngestServiceError。"""
    _configure(monkeypatch)

    def _boom(request):
        raise httpx.ConnectError("all attempts failed")

    sent["handler"] = _boom

    with pytest.raises(ingest_client.IngestServiceError, match="调用失败"):
        asyncio.run(ingest_client.trigger_chunk(1))


def test_trigger_chunk_without_url(monkeypatch):
    """摄取入口没配 chunk 地址：报错而不是"200 了但什么都没发生"。"""
    _configure(monkeypatch, chunk="")
    with pytest.raises(ingest_client.IngestServiceError, match="CHUNK_SERVICE_URL"):
        asyncio.run(ingest_client.trigger_chunk(1))


def test_trigger_vector_without_url(monkeypatch):
    """切完没配 vector 地址也必须报错：这一跳丢了就是用户看得见的白干。"""
    _configure(monkeypatch, vector="")
    with pytest.raises(ingest_client.IngestServiceError, match="VECTOR_SERVICE_URL"):
        asyncio.run(ingest_client.trigger_vector(1, False))


def test_call_with_empty_url(monkeypatch):
    """_call 自己的地板：地址为空连请求都不该发。"""
    with pytest.raises(ingest_client.IngestServiceError, match="对端服务地址未配置"):
        asyncio.run(ingest_client._call("POST", ""))


# ==================== 降级：没有下游 ≠ 调用会失败 ====================
def test_vector_trigger_returns_none_without_downstream(monkeypatch):
    """没配 vector 地址 → None：ChunkProcessor 据此就地 ready，而不是攒一堆卡在 chunked 的文档。"""
    _configure(monkeypatch, vector="")
    assert ingest_client.vector_trigger() is None


def test_vector_trigger_returns_the_real_call(monkeypatch):
    _configure(monkeypatch)
    assert ingest_client.vector_trigger() is ingest_client.trigger_vector


def test_maintenance_endpoints_share_vector_base(sent, monkeypatch):
    """api 不装 pymilvus：懒建 collection、删库、删文档的向量清理全转调 vector。"""
    _configure(monkeypatch)

    asyncio.run(ingest_client.ensure_kb_collection(9))
    asyncio.run(ingest_client.drop_kb_collection(9))
    asyncio.run(ingest_client.delete_doc_vectors(9, 3))

    assert [(r.method, str(r.url)) for r in sent["requests"]] == [
        ("POST", "http://vector-svc:8002/vector/v1/bases/9/collection"),
        ("DELETE", "http://vector-svc:8002/vector/v1/bases/9/collection"),
        ("DELETE", "http://vector-svc:8002/vector/v1/documents/3/vectors?kb_id=9"),
    ]


def test_maintenance_noops_when_vector_not_configured(sent, monkeypatch):
    """没配向量层的语义是"就当这件事做完了"：既不发请求也不报错（否则删文档变成用户可见的 500）。"""
    _configure(monkeypatch, vector="")

    asyncio.run(ingest_client.ensure_kb_collection(9))
    asyncio.run(ingest_client.drop_kb_collection(9))
    asyncio.run(ingest_client.delete_doc_vectors(9, 3))

    assert sent["requests"] == []


# ==================== 发送侧：混合召回（本模块唯一“要拿返回值”的调用）====================
def test_search_kb_path_body_and_own_timeout(sent, monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(settings, "retrieval_call_timeout_seconds", 31.0)
    sent["handler"] = lambda request: httpx.Response(
        200, json={"enabled": True, "results": [{"chunk_id": 7, "document_id": 3, "score": 0.03}]}
    )

    out = asyncio.run(ingest_client.search_kb(9, "备份策略", top_k=30))

    req = sent["requests"][0]
    assert (req.method, str(req.url)) == ("POST", "http://vector-svc:8002/vector/v1/bases/9/search")
    assert json.loads(req.content) == {"query": "备份策略", "top_k": 30}
    # 超时单独给：对端那一跳内部还要发一次 query 嵌入，沿用 10s 受理超时会误杀冷启动
    assert sent["kwargs"][0]["timeout"].read == 31.0
    assert out == [{"chunk_id": 7, "document_id": 3, "score": 0.03}]


def test_search_kb_omits_top_k_when_not_given(sent, monkeypatch):
    """不传 top_k 就不写这个字段：让对端用自己的 retrieval_top_k，不在两侧各留一个默认值。"""
    _configure(monkeypatch)
    asyncio.run(ingest_client.search_kb(9, "q"))
    assert json.loads(sent["requests"][0].content) == {"query": "q"}


def test_search_kb_layer_disabled_is_empty_not_error(sent, monkeypatch):
    """向量层未启用时对端报 enabled=false + 空结果：本层就当“没查到”，不抛。"""
    _configure(monkeypatch)
    sent["handler"] = lambda request: httpx.Response(200, json={"enabled": False, "results": []})
    assert asyncio.run(ingest_client.search_kb(9, "q")) == []


def test_search_kb_upstream_failure_is_explicit(sent, monkeypatch):
    """503（嵌入端点坏了/Milvus 查不了）必须报错：吞成空结果就把“检索挂了”伪装成“没查到”。"""
    _configure(monkeypatch)
    sent["handler"] = lambda request: httpx.Response(503, text="查询向量化失败")
    with pytest.raises(ingest_client.IngestServiceError, match="503"):
        asyncio.run(ingest_client.search_kb(9, "q"))


def test_search_kb_without_url_raises_instead_of_noop(sent, monkeypatch):
    """与几个维护类调用相反：检索没地址必须报错，不然问答会静默变成“无上下文直答”。"""
    _configure(monkeypatch, vector="")
    with pytest.raises(ingest_client.IngestServiceError, match="VECTOR_SERVICE_URL"):
        asyncio.run(ingest_client.search_kb(9, "q"))
    assert sent["requests"] == []


def test_search_kb_rejects_shaped_wrong_payload(sent, monkeypatch):
    """响应形态不对就是契约破了：宁可报错也不把奇怪结构当候选往下送。"""
    _configure(monkeypatch)
    sent["handler"] = lambda request: httpx.Response(200, json={"enabled": True, "results": {"a": 1}})
    with pytest.raises(ingest_client.IngestServiceError, match="形态不符"):
        asyncio.run(ingest_client.search_kb(9, "q"))


# ==================== 接收侧：内部凭据 ====================
def _auth_app() -> FastAPI:
    app = FastAPI()

    @app.get("/guarded", dependencies=[Depends(require_internal_token)])
    async def guarded() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/open")
    async def open_route() -> dict[str, bool]:
        return {"ok": True}

    return app


def test_wrong_token_rejected(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "expected")

    resp = TestClient(_auth_app()).get("/guarded", headers={INTERNAL_TOKEN_HEADER: "guess"})

    assert resp.status_code == 401
    assert "内部调用凭据" in resp.json()["detail"]
    # 报错得顺手说明"要带什么"：否则运维只看到一个 401，得翻代码才知道头名
    assert resp.headers[INTERNAL_TOKEN_HEADER] == "required"


def test_missing_token_rejected(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "expected")

    assert TestClient(_auth_app()).get("/guarded").status_code == 401


def test_matching_token_passes(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "expected")

    resp = TestClient(_auth_app()).get("/guarded", headers={INTERNAL_TOKEN_HEADER: "expected"})

    assert resp.status_code == 200


def test_empty_config_allows_everything(monkeypatch):
    """未配置密钥时放行：这是"本地开发零配置"的有意为之，生产由 compose 的 :? 强制注入。"""
    monkeypatch.setattr(settings, "internal_api_token", "")

    assert TestClient(_auth_app()).get("/guarded").status_code == 200


def test_health_needs_no_credentials(monkeypatch):
    """健康检查不经鉴权：容器编排/Nginx 探针不带凭据，卡住就是把正常服务判死。"""
    monkeypatch.setattr(settings, "internal_api_token", "expected")

    assert TestClient(_auth_app()).get("/open").status_code == 200


# ==================== 接收侧：整棵路由树都挂上鉴权 ====================
def test_business_routes_require_token_on_both_services(monkeypatch):
    """两个内部服务的每条业务路由都默认要凭据（在 include_router 一处挂）。

    vector 入口被内部误调烧的是真金白银的 embedding 配额，不是可回滚的读操作。
    """
    from chunk_service.main import app as chunk_app
    from vector_service.main import app as vector_app

    monkeypatch.setattr(settings, "internal_api_token", "expected")
    client = TestClient(chunk_app)  # 不进 with：跳过 lifespan，本用例只验鉴权

    assert client.post("/chunk/v1/documents/1/process").status_code == 401
    assert client.get("/health").status_code == 200  # 探针始终要能问

    client = TestClient(vector_app)
    assert client.post("/vector/v1/documents/1/embed", json={}).status_code == 401
    assert client.delete("/vector/v1/bases/9/collection").status_code == 401
    # 新增的读路径也一样：它经 include_router 统一挂鉴权，不因为“只是查”而豁免
    assert client.post("/vector/v1/bases/9/search", json={"query": "x"}).status_code == 401
    # 视觉转写那对也不能例外：status 会泄露“配过几个端点”，extract 直接花的是真钱
    assert client.get("/vector/v1/vision/status").status_code == 401
    body = {"png_b64": "AAAAAAAA", "page_no": 1}
    assert client.post("/vector/v1/vision/extract", json=body).status_code == 401


# ==================== 接收侧：混合召回端点 ====================
_UNSET = object()  # 哨兵：默认值不能用 None——本组里 None 另有语义（库不存在 / 装配拦截）


def _search_client(monkeypatch, *, enabled=True, kb=_UNSET, hybrid=None, embedder=_UNSET):
    """把检索端点的四个外部依赖都换成替身，返回 (client, 递经 hybrid_search 的参数列表)。

    kb 传 None 表示“库不存在”；embedder 传 None 表示“装配拦截”（build_embedder_for_kb 抛错）。
    """
    from types import SimpleNamespace

    from vector_service import vector_store
    from vector_service import processor as vector_pipeline

    calls: list[dict] = []
    monkeypatch.setattr(vector_store, "is_enabled", lambda: enabled)
    monkeypatch.setattr("common.core.database.AsyncSessionLocal", _session_scope)
    kb_obj = SimpleNamespace(embedding_dim=4) if kb is _UNSET else kb
    monkeypatch.setattr(
        "common.repositories.kb_repo.KnowledgeBaseRepository",
        Mock(return_value=SimpleNamespace(get_by_id=AsyncMock(return_value=kb_obj))),
    )
    if embedder is None:
        async def _blocked(session, *, dim):
            raise RuntimeError(f"维度不符：端点不是 {dim}")
        monkeypatch.setattr(vector_pipeline, "build_embedder_for_kb", _blocked)
    else:
        if embedder is _UNSET:  # 默认给一个“能嵌出定长向量”的替身
            embedder = SimpleNamespace(embed=AsyncMock(return_value=[[0.5, 0.5]]))
        monkeypatch.setattr(
            vector_pipeline, "build_embedder_for_kb", AsyncMock(return_value=embedder)
        )

    def _hybrid(kb_id, **kwargs):
        calls.append(kwargs | {"kb_id": kb_id})
        if callable(hybrid):
            return hybrid(kb_id, **kwargs)  # 给可调用体同样的入参，方便它抛错
        return hybrid or []

    monkeypatch.setattr(vector_store, "hybrid_search", _hybrid)
    # 本组用例不验鉴权，把本地开发的“空 token 即放行”钉住免受宿主 .env 影响
    monkeypatch.setattr(settings, "internal_api_token", "")
    from vector_service.main import app as vector_app

    return TestClient(vector_app), calls


def test_search_endpoint_reports_empty_when_vector_layer_off(monkeypatch):
    """没配向量层时检索回空结果：语义上“没得查”确实就是空，不该把降级变成用户看得见的报错。"""
    client, calls = _search_client(monkeypatch, enabled=False)

    resp = client.post("/vector/v1/bases/9/search", json={"query": "备份策略"})

    assert resp.status_code == 200
    assert resp.json() == {"enabled": False, "results": []}
    assert calls == []


def test_search_endpoint_ships_query_to_both_routes_and_hides_content(monkeypatch):
    """递经向量层的必须是一句原文 + 一个 dense 向量；回给调用方的只有 id 与分数。"""
    monkeypatch.setattr(settings, "retrieval_candidate_k", 30)
    monkeypatch.setattr(settings, "retrieval_rrf_k", 60)
    client, calls = _search_client(
        monkeypatch, hybrid=[(7, 3, 0.032), (9, 3, 0.016)]
    )

    resp = client.post("/vector/v1/bases/9/search", json={"query": "备份策略", "top_k": 2})

    assert resp.status_code == 200
    body = resp.json()
    assert body["enabled"] is True
    assert body["results"] == [
        {"chunk_id": 7, "document_id": 3, "score": 0.032},
        {"chunk_id": 9, "document_id": 3, "score": 0.016},
    ]
    # 正文不返：那份只是索引副本，调用方回 MySQL 取才能拿到真相（也省一回带宽）
    assert all("content" not in r for r in body["results"])
    (call,) = calls
    assert call["dense"] == [0.5, 0.5] and call["query_text"] == "备份策略"
    assert call["k"] == 2 and call["candidate"] == 30 and call["rrf_k"] == 60


def test_search_endpoint_falls_back_to_settings_top_k(monkeypatch):
    """不传 top_k 就用服务端的 retrieval_top_k：调用方不必每个请求重复表态同一个数。"""
    monkeypatch.setattr(settings, "retrieval_top_k", 4)
    client, calls = _search_client(monkeypatch)

    assert client.post("/vector/v1/bases/9/search", json={"query": "q"}).status_code == 200
    assert calls[0]["k"] == 4


def test_search_endpoint_clamps_top_k_to_candidate(monkeypatch):
    """top_k 超过单路候选集就没意义（两路各只取 candidate 条）：夹住而不是多回几条。"""
    monkeypatch.setattr(settings, "retrieval_candidate_k", 30)
    client, calls = _search_client(monkeypatch)

    client.post("/vector/v1/bases/9/search", json={"query": "q", "top_k": 999})

    assert calls[0]["k"] == 30


@pytest.mark.parametrize("query", ["", "   ", "x" * 2001])
def test_search_endpoint_rejects_unusable_query(monkeypatch, query):
    """空串、纯空白、超长都直接 422：它们进了分词器什么也匹配不上，还要白付一次嵌入调用。"""
    client, calls = _search_client(monkeypatch)

    assert client.post("/vector/v1/bases/9/search", json={"query": query}).status_code == 422
    assert calls == []


def test_search_endpoint_missing_kb_is_404(monkeypatch):
    client, calls = _search_client(monkeypatch, kb=None)

    assert client.post("/vector/v1/bases/9/search", json={"query": "q"}).status_code == 404
    assert calls == []


def test_search_endpoint_blocks_dim_mismatch_with_readable_error(monkeypatch):
    """端点维度与本库不符：409 + 人话，而不是 500 或者一堆无意义的 dense 分数。"""
    client, calls = _search_client(monkeypatch, embedder=None)

    resp = client.post("/vector/v1/bases/9/search", json={"query": "q"})

    assert resp.status_code == 409
    assert "维度不符" in resp.json()["detail"]
    assert calls == []


def test_search_endpoint_reports_embedding_failure_as_503(monkeypatch):
    """查询侧嵌入失败（上游拖死/配额打光）也是依赖问题：503，不是 500 traceback。"""
    from types import SimpleNamespace

    from vector_service.embedding import EmbeddingError

    async def _dead(texts):
        raise EmbeddingError("嵌入调用失败: HTTP 503")

    client, calls = _search_client(
        monkeypatch, embedder=SimpleNamespace(embed=_dead)
    )

    resp = client.post("/vector/v1/bases/9/search", json={"query": "q"})

    assert resp.status_code == 503
    assert "查询向量化失败" in resp.json()["detail"]
    assert calls == []  # 没拿到 dense 就不该去碰向量层


def test_search_endpoint_reports_vector_layer_failure_as_503(monkeypatch):
    """向量层查不到是依赖不可用，不是调用方请求写错：503 与 4xx 分开才不会让人去改查询。"""
    from vector_service import vector_store

    def _boom(kb_id, **_kwargs):
        raise vector_store.VectorStoreError("collection kb_9 查不了")

    client, _ = _search_client(monkeypatch, hybrid=_boom)

    resp = client.post("/vector/v1/bases/9/search", json={"query": "q"})

    assert resp.status_code == 503
    assert "collection kb_9 查不了" in resp.json()["detail"]


# ==================== 启动期复位：签名逼调用方表态 ====================
@asynccontextmanager
async def _session_scope():
    """lifespan 只需要一个能 async with 的会话，不需要真库。"""
    yield AsyncMock()


def _reset_app(monkeypatch, in_flight, msg):
    """造一个内部服务：复位函数与 AsyncSessionLocal 都换成替身，只验"扫了哪一组、给了什么理由"。"""
    recorded: list[tuple] = []

    async def _fake_reset(session, statuses, *, reason):
        recorded.append((statuses, reason))
        return 0

    monkeypatch.setattr(contract, "reset_interrupted_ingests", _fake_reset)
    monkeypatch.setattr("common.core.database.AsyncSessionLocal", _session_scope)
    app = service_app.create_service_app(
        title="fake", router=APIRouter(), in_flight=in_flight, interrupted_msg=msg
    )
    return app, recorded


def test_lifespan_resets_only_its_own_group(monkeypatch):
    """每个服务只复位自己那段的在途态：这条边界由 create_service_app 的签名强制。"""
    app, recorded = _reset_app(monkeypatch, contract.CHUNK_IN_FLIGHT, contract.CHUNK_INTERRUPTED_MSG)

    with TestClient(app):
        pass

    assert recorded == [(contract.CHUNK_IN_FLIGHT, contract.CHUNK_INTERRUPTED_MSG)]


def test_lifespan_reset_vector_group(monkeypatch):
    app, recorded = _reset_app(monkeypatch, contract.VECTOR_IN_FLIGHT, contract.VECTOR_INTERRUPTED_MSG)

    with TestClient(app):
        pass

    assert recorded == [(contract.VECTOR_IN_FLIGHT, contract.VECTOR_INTERRUPTED_MSG)]


def test_lifespan_reset_failure_does_not_block_startup(monkeypatch):
    """复位只是清尸体：清不掉也远比"服务起不来"便宜，异常必须咽在 lifespan 里。"""

    async def _boom(*_args, **_kw):
        raise RuntimeError("db 还没就绪")

    monkeypatch.setattr(contract, "reset_interrupted_ingests", _boom)
    monkeypatch.setattr("common.core.database.AsyncSessionLocal", _session_scope)
    app = service_app.create_service_app(
        title="fake",
        router=APIRouter(),
        in_flight=contract.CHUNK_IN_FLIGHT,
        interrupted_msg=contract.CHUNK_INTERRUPTED_MSG,
    )

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200


# ==================== api 侧的"尽力而为"包装 ====================
# (client 函数名, 包装层, 参数)：三个向量副作用全是"已提交后的尾巴"，语义同一套
_SIDE_EFFECTS = [
    ("ensure_kb_collection", kb_vector.ensure_collection_for_kb, (9,)),
    ("drop_kb_collection", kb_vector.drop_collection_for_kb, (9,)),
    ("delete_doc_vectors", kb_vector.delete_vectors_for_doc, (9, 3)),
]


@pytest.mark.parametrize("client_fn, wrapper, args", _SIDE_EFFECTS)
def test_post_commit_side_effects_never_propagate(monkeypatch, client_fn, wrapper, args):
    """MySQL 事务已提交、响应已生成：这里失败只该是一条 warning。

    把已成功的删除/上传报成 500，比遗留一批孤儿向量贵得多（检索按 del_flag 过滤，
    孤儿向量不碍正确性，留给容量对账）。
    """
    async def _raise(*_a, **_kw):
        raise ingest_client.IngestServiceError("vector 服务没起来")

    monkeypatch.setattr(ingest_client, client_fn, _raise)

    asyncio.run(wrapper(*args))  # "不抛"就是本条用例的全部断言


@pytest.mark.parametrize("client_fn, wrapper, args", _SIDE_EFFECTS)
def test_post_commit_side_effects_reach_the_client(sent, monkeypatch, client_fn, wrapper, args):
    """壳不能吞成 no-op：不转调对端就等于旧向量永远留在 Milvus 里没人清。"""
    _configure(monkeypatch)

    asyncio.run(wrapper(*args))

    assert len(sent["requests"]) == 1


def test_upload_auto_ingest_failure_leaves_upload_intact(sent, monkeypatch):
    """上传后的自动摄取触发失败不撤销上传：停在 pending 等用户手动摄取即可。"""
    _configure(monkeypatch, chunk="")  # 没配 chunk 地址：trigger_chunk 必抛

    asyncio.run(knowledge_routes._trigger_chunk_quiet(1))  # 不得穿抛


def test_upload_auto_ingest_reaches_chunk_service(sent, monkeypatch):
    _configure(monkeypatch)

    asyncio.run(knowledge_routes._trigger_chunk_quiet(1))

    assert str(sent["requests"][0].url) == "http://chunk-svc:8001/chunk/v1/documents/1/process"
