"""VLM 视觉转写链路：vector 侧实现体 → 内部 REST 两端 → chunk 侧注入 → 装配降级。

为什么单独成一个文件：这条链横跨三个进程角色（chunk 判定、vector 代解代调、上游供应商），
每一跳的失败语义都不同，混进取向或摄取主文件里就会分不清"谁该报什么错"。用例按四段钉：
1. 实现体只认 OpenAI 兼容 chat 的形状，且**残缺即失败**（截断/空转写都抛错，不返半页）；
2. 端点把"配置态"与"上游态"分码（409 / 503），空串绝不作为 2xx 回去；
3. chunk 只经由内部 REST，自己既不解密的凭据也不装新依赖；
4. 装配的 None 只在"明确没配"时给出——对端问不通必须失败，否则占位块会连着切片指纹入库。

约定同既有测试：不用 pytest-asyncio，asyncio.run 驱动；传输层用 httpx.MockTransport。
运行（在 backend 目录）：
    python -m pytest tests/test_vision_extract.py -v
"""
from __future__ import annotations

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from common.core import ingest_client
from common.core.config import settings
from common.models.kb_document import DocStatus, KbDocument
from vector_service.vision import (
    OpenAICompatVisionExtractor,
    VisionError,
    build_extractor,
    build_extractor_for_use,
)

# 打补丁前抓住真类：替身内部仍要用它造 client，只是把传输层换成 MockTransport
_REAL_ASYNC_CLIENT = httpx.AsyncClient
_PNG = b"\x89PNG\r\n\x1a\n fake-png-bytes"


def _chat_body(text: str = "# 标题\n\n正文", *, finish: str = "stop", content: object = None) -> dict:
    """一条最小 OpenAI 兼容 chat 响应体；content 传 list 用来验 content parts 形态。"""
    return {
        "choices": [
            {
                "message": {"content": text if content is None else content},
                "finish_reason": finish,
            }
        ]
    }


@pytest.fixture
def upstream(monkeypatch):
    """实现体 → 供应商那一跳的替身。handler 可返回单个响应，也可返回列表按序消费。"""
    box: dict = {
        "handler": lambda request: httpx.Response(200, json=_chat_body()),
        "requests": [],
        "kwargs": [],
    }

    def _factory(**kwargs):
        box["kwargs"].append(kwargs)  # 造 client 时的参数：用来验 timeout 这类构造期契约
        kwargs.pop("transport", None)
        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(_dispatch), **kwargs)

    def _dispatch(request):
        box["requests"].append(request)
        handler = box["handler"]
        if isinstance(handler, list):
            # 按序消费、最后一条重复：重试类用例不必为“之后还会发几次”操心
            handler = handler.pop(0) if len(handler) > 1 else handler[0]
        return handler(request)

    monkeypatch.setattr(httpx, "AsyncClient", _factory)
    return box


@pytest.fixture
def sleeps(monkeypatch):
    """录下退避实际睡了多少，而不是真睡：重试类用例都要看这个数才知道判据对不对。"""
    import vector_service.vision as vision_mod

    got: list[float] = []

    async def _sleep(seconds: float) -> None:
        got.append(seconds)

    monkeypatch.setattr(vision_mod.asyncio, "sleep", _sleep)
    return got


def _extractor(**kw) -> OpenAICompatVisionExtractor:
    """默认关重试（retry_max_attempts=1）：不关的话快败类用例也会睡出真时间。"""
    args: dict = {
        "base_url": "https://vlm.test/v1",
        "api_key": "secret",
        "model": "vlm-x",
        "retry_max_attempts": 1,
        "retry_base_delay": 0.0,
        "retry_max_delay": 0.0,
    }
    args.update(kw)
    return OpenAICompatVisionExtractor(**args)


def _call(extractor: OpenAICompatVisionExtractor) -> str:
    return asyncio.run(extractor.extract_markdown(png=_PNG, page_no=7))


# ==================== 1. 实现体：请求形状与"残缺即失败" ====================
def test_request_is_openai_chat_with_image(upstream):
    """URL 由 chat_url 收口（贴全/贴 /v1 都行）、图走 data URL、显式带 max_tokens。"""
    upstream["handler"] = lambda request: httpx.Response(200, json=_chat_body("转写结果"))

    assert _call(_extractor()) == "转写结果"
    (req,) = upstream["requests"]
    assert (req.method, str(req.url)) == ("POST", "https://vlm.test/v1/chat/completions")
    body = json.loads(req.content)
    assert body["model"] == "vlm-x" and body["stream"] is False
    assert body["max_tokens"] == settings.vlm_max_output_tokens
    assert req.headers["Authorization"] == "Bearer secret"
    parts = body["messages"][0]["content"]
    assert parts[0]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(_PNG).decode()
    assert parts[1]["type"] == "text"


def test_page_number_never_reaches_the_prompt(upstream):
    """页码只进错误文案：写进提示词会诱导模型在 Markdown 里补一个不存在的页标题。"""
    _call(_extractor())
    prompt = json.loads(upstream["requests"][0].content)["messages"][0]["content"][1]["text"]
    assert "7" not in prompt and "页码" not in prompt


def test_model_key_absent_for_proxy_endpoints(upstream):
    """model 留空就不带这个字段：自建/代理端点常不需要模型名，带一个空串反而 400。"""
    _call(_extractor(model=""))
    assert "model" not in json.loads(upstream["requests"][0].content)


def test_content_parts_response_is_accepted(upstream):
    """一部分带图模型按 content parts 回；只认字符串就是对这些端点报"形状异常"。"""
    upstream["handler"] = lambda request: httpx.Response(
        200, json=_chat_body(content=[{"type": "text", "text": "甲"}, {"type": "text", "text": "乙"}])
    )
    assert _call(_extractor()) == "甲\n乙"


def test_truncated_output_fails_instead_of_returning_half_page(upstream):
    """finish_reason=length 是唯一能说"这页没转完"的字段：半页正文比一次失败难发现得多。"""
    upstream["handler"] = lambda request: httpx.Response(
        200, json=_chat_body("只写到一半", finish="length")
    )
    with pytest.raises(VisionError, match="max_tokens 截断"):
        _call(_extractor())


def test_blank_transcription_fails(upstream):
    """空白转写与"这页真没字"在下游不可区分，而无字图早在筛选阶段被拦——当失败处理更安全。"""
    upstream["handler"] = lambda request: httpx.Response(200, json=_chat_body("   \n "))
    with pytest.raises(VisionError, match="空内容"):
        _call(_extractor())


def test_non_chat_response_shape_is_named(upstream):
    upstream["handler"] = lambda request: httpx.Response(200, json={"result": "whatever"})
    with pytest.raises(VisionError, match="不是 OpenAI 兼容"):
        _call(_extractor())


# ==================== 2. 实现体：错误分类与退避 ====================
@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
def test_deterministic_failures_do_not_retry(upstream, status_code):
    """密钥填错重试三次只是把一分钟糊在永远不通的配置上：这些必须一次就败。"""
    upstream["handler"] = lambda request: httpx.Response(status_code, text="nope")
    with pytest.raises(VisionError, match=f"HTTP {status_code}"):
        _call(_extractor(retry_max_attempts=3, retry_base_delay=0.0))
    assert len(upstream["requests"]) == 1


def test_gateway_error_retries_then_reports(upstream, sleeps):
    """5xx 是"现在不行"：退避后重试，次数用尽才报错，且消息里带着最后一次状态码。"""
    upstream["handler"] = [lambda request: httpx.Response(503, text="busy")] * 2

    with pytest.raises(VisionError, match="HTTP 503"):
        _call(_extractor(retry_max_attempts=2, retry_base_delay=3.0, retry_max_delay=3.0))
    assert len(upstream["requests"]) == 2
    assert len(sleeps) == 1  # 只睡了一次：次数含首次


def test_retry_after_is_honoured_then_capped(upstream, sleeps):
    """429 优先听上游的 Retry-After（数值形），但封顶在 retry_max_delay：防一个 3600 挂死整篇。"""
    upstream["handler"] = [
        lambda request: httpx.Response(429, headers={"Retry-After": "1"}, text="slow down"),
        lambda request: httpx.Response(200, json=_chat_body("恢复")),
    ]
    assert _call(_extractor(retry_max_attempts=2, retry_max_delay=30.0)) == "恢复"
    assert sleeps == [1.0]

    sleeps.clear()
    upstream["handler"] = [
        lambda request: httpx.Response(429, headers={"Retry-After": "3600"}),
        lambda request: httpx.Response(200, json=_chat_body("again")),
    ]
    assert _call(_extractor(retry_max_attempts=2, retry_max_delay=5.0)) == "again"
    assert sleeps == [5.0]


def test_transport_error_is_retried(upstream, sleeps):
    """连不上/超时也进同一套退避：扫描件动辄上百张图，一次网络抖动不该废掉整篇。"""
    def _flaky(request):
        if len(upstream["requests"]) == 1:
            raise httpx.ConnectError("boom")
        return httpx.Response(200, json=_chat_body("ok"))

    upstream["handler"] = _flaky
    assert _call(_extractor(retry_max_attempts=2, retry_base_delay=1.0, retry_max_delay=1.0)) == "ok"
    assert len(sleeps) == 1


def test_none_means_settings_and_explicit_wins(monkeypatch):
    """None=读 Settings 的分层惯例：构造里不留字面量，否则同一个旋钮两处真值。"""
    monkeypatch.setattr(settings, "vlm_timeout_seconds", 77.0)
    monkeypatch.setattr(settings, "vlm_max_output_tokens", 1234)
    default, explicit = _extractor(), _extractor(timeout=5.0, max_output_tokens=9)
    assert (default._timeout, default._max_output_tokens) == (77.0, 1234)
    assert (explicit._timeout, explicit._max_output_tokens) == (5.0, 9)


# ==================== 3. 构造入口：凭据缺失怎么报 ====================
def test_build_requires_api_key():
    with pytest.raises(VisionError, match="API Key"):
        build_extractor(base_url="https://vlm.test/v1", model="m", api_key="")


def _patch_vlm(monkeypatch, endpoint):
    import common.services.vlm_config_service as vcs

    svc = Mock(return_value=SimpleNamespace(get_active_endpoint=AsyncMock(return_value=endpoint)))
    monkeypatch.setattr(vcs, "VlmConfigService", svc)


def test_for_use_reports_missing_endpoint_as_error_not_none(monkeypatch):
    """走到这里还没有端点=选用位被删空这类配置事故，静默返回 None 会让整篇按缺页入库。"""
    _patch_vlm(monkeypatch, None)
    with pytest.raises(VisionError, match="未配置 VLM 端点"):
        asyncio.run(build_extractor_for_use(AsyncMock()))


def test_for_use_passes_decrypted_package(monkeypatch, upstream):
    _patch_vlm(monkeypatch, {"base_url": "https://vlm.test/v1", "model": "", "api_key": "sk"})
    _call(asyncio.run(build_extractor_for_use(AsyncMock())))
    body = json.loads(upstream["requests"][0].content)
    assert "model" not in body and upstream["requests"][0].headers["Authorization"] == "Bearer sk"


# ==================== 4. 接收侧：vector 的两个端点 ====================


@asynccontextmanager
async def _session_scope():
    """端点只需要一个能 async with 的会话，不需要真库。"""
    yield AsyncMock()


def _vector_client(monkeypatch, *, configured=True, markdown="# 页", build_exc=None, extract_exc=None):
    """把转写端点的三个外部依赖（会话、VLM 端点读取、提取器）换成替身，回 (client, 提取器)。

    build_exc 非空时根本不会给出提取器（回 None）：对应“配置态”那条 409 分支。
    """
    import vector_service.vision as vision_mod

    monkeypatch.setattr("common.core.database.AsyncSessionLocal", _session_scope)
    svc = Mock(
        return_value=SimpleNamespace(
            has_any_endpoint=AsyncMock(return_value=configured),
            get_active_endpoint=AsyncMock(return_value=None),
        )
    )
    monkeypatch.setattr("common.services.vlm_config_service.VlmConfigService", svc)
    extractor = None
    if build_exc is None:
        extractor = SimpleNamespace(
            extract_markdown=AsyncMock(return_value=markdown, side_effect=extract_exc)
        )

        async def _ok(session):
            return extractor

        monkeypatch.setattr(vision_mod, "build_extractor_for_use", _ok)
    else:
        async def _blocked(session):
            raise build_exc

        monkeypatch.setattr(vision_mod, "build_extractor_for_use", _blocked)
    # 本组不验鉴权（鉴权在 test_ingest_services 里钉），把“空 token 即放行”钉死免受宿主 .env 影响
    monkeypatch.setattr(settings, "internal_api_token", "")
    from vector_service.main import app as vector_app

    return TestClient(vector_app), extractor


def test_status_asks_existence_without_decrypting(monkeypatch):
    """status 只回答“登记过没有”，**不能**顺带解一次密：解不开会被抹平成“没配”。"""
    import common.services.vlm_config_service as vcs

    client, _ = _vector_client(monkeypatch)
    # Harness 之后重新接管：要拿到同一个 svc 替身才能断言它走了哪一半
    svc = Mock(
        return_value=SimpleNamespace(
            has_any_endpoint=AsyncMock(return_value=True),
            get_active_endpoint=AsyncMock(return_value=None),
        )
    )
    monkeypatch.setattr(vcs, "VlmConfigService", svc)

    assert client.get("/vector/v1/vision/status").json() == {"configured": True}
    svc.return_value.has_any_endpoint.assert_awaited_once()
    svc.return_value.get_active_endpoint.assert_not_awaited()


def test_status_reports_not_configured(monkeypatch):
    client, _ = _vector_client(monkeypatch, configured=False)
    assert client.get("/vector/v1/vision/status").json() == {"configured": False}


def test_extract_decodes_png_and_returns_markdown(monkeypatch):
    client, extractor = _vector_client(monkeypatch, markdown="# 扫描页正文")

    resp = client.post(
        "/vector/v1/vision/extract",
        json={"png_b64": base64.b64encode(_PNG).decode(), "page_no": 3},
    )

    assert resp.status_code == 200
    # page_no 原样回带：chunk 侧逐图串行，对不上号就不知道这段转写属于哪页
    assert resp.json() == {"page_no": 3, "markdown": "# 扫描页正文"}
    assert extractor.extract_markdown.await_args.kwargs == {"png": _PNG, "page_no": 3}


@pytest.mark.parametrize("png_b64", ["@@@@@@@@", "========", "AAAA"])
def test_extract_rejects_unusable_image_payload(monkeypatch, png_b64):
    """非法/解码后为空的 base64 是调用方写错了：422，而且一发请求都不发。"""
    client, extractor = _vector_client(monkeypatch)

    resp = client.post("/vector/v1/vision/extract", json={"png_b64": png_b64, "page_no": 1})

    assert resp.status_code == 422
    assert extractor is None or not extractor.extract_markdown.await_count


def test_extract_requires_positive_page_no(monkeypatch):
    client, _ = _vector_client(monkeypatch)
    body = {"png_b64": base64.b64encode(_PNG).decode(), "page_no": 0}
    assert client.post("/vector/v1/vision/extract", json=body).status_code == 422


def test_endpoint_configuration_fault_is_409_not_503(monkeypatch):
    """没选用端点/密文解不开是“该去设置页”，与“对端现在忙”分开才不会被当成网络问题去查。"""
    client, _ = _vector_client(monkeypatch, build_exc=VisionError("未配置 VLM 端点：请管理员登记"))

    resp = client.post(
        "/vector/v1/vision/extract",
        json={"png_b64": base64.b64encode(_PNG).decode(), "page_no": 1},
    )

    assert resp.status_code == 409
    assert "未配置 VLM 端点" in resp.json()["detail"]


def test_upstream_transcription_failure_is_503(monkeypatch):
    client, _ = _vector_client(monkeypatch, extract_exc=VisionError("上游 HTTP 503"))

    resp = client.post(
        "/vector/v1/vision/extract",
        json={"png_b64": base64.b64encode(_PNG).decode(), "page_no": 1},
    )

    assert resp.status_code == 503
    assert "上游 HTTP 503" in resp.json()["detail"]


# ==================== 5. 发送侧：chunk 经内部 REST ===================
def _configure(monkeypatch, *, vector="http://vector-svc:8002", token=""):
    monkeypatch.setattr(settings, "vector_service_url", vector)
    monkeypatch.setattr(settings, "internal_api_token", token)


def test_client_path_body_and_own_timeout(upstream, monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(settings, "vlm_call_timeout_seconds", 241.0)
    upstream["handler"] = lambda request: httpx.Response(
        200, json={"page_no": 7, "markdown": "# 页"}
    )

    assert asyncio.run(ingest_client.vision_extract(_PNG, 7)) == "# 页"
    (req,) = upstream["requests"]
    assert (req.method, str(req.url)) == ("POST", "http://vector-svc:8002/vector/v1/vision/extract")
    assert json.loads(req.content) == {"png_b64": base64.b64encode(_PNG).decode(), "page_no": 7}
    assert upstream["kwargs"][0]["timeout"].read == 241.0


@pytest.mark.parametrize("payload", [{"page_no": 1}, {"markdown": 3, "page_no": 1}])
def test_client_rejects_shaped_wrong_transcription_response(upstream, monkeypatch, payload):
    """缺字段或类型不对就是契约破了：把 None/数字当正文呷进去，后面就是一堆空切片。"""
    _configure(monkeypatch)
    upstream["handler"] = lambda request: httpx.Response(200, json=payload)
    with pytest.raises(ingest_client.IngestServiceError, match="markdown"):
        asyncio.run(ingest_client.vision_extract(_PNG, 1))


def test_client_carries_upstream_detail(upstream, monkeypatch):
    """对端的 409/503 文案里带着可执行指引（去哪调哪个旋钮），必须原样透到文档上。"""
    _configure(monkeypatch)
    upstream["handler"] = lambda request: httpx.Response(503, text="第 7 页转写输出被截断")
    with pytest.raises(ingest_client.IngestServiceError, match="被截断"):
        asyncio.run(ingest_client.vision_extract(_PNG, 7))


def test_status_sends_get_and_reads_flag(upstream, monkeypatch):
    _configure(monkeypatch)
    upstream["handler"] = lambda request: httpx.Response(200, json={"configured": True})
    assert asyncio.run(ingest_client.vision_configured()) is True
    (req,) = upstream["requests"]
    assert (req.method, str(req.url)) == ("GET", "http://vector-svc:8002/vector/v1/vision/status")

    upstream["requests"].clear()
    upstream["handler"] = lambda request: httpx.Response(200, json={})
    assert asyncio.run(ingest_client.vision_configured()) is False


def test_client_without_vector_url_fails_loudly(upstream, monkeypatch):
    """这里不降级：提取器已被注入却没地址，静默回 False 就是把“没配”吹成事实。"""
    _configure(monkeypatch, vector="")
    for fn in (ingest_client.vision_configured, lambda: ingest_client.vision_extract(_PNG, 1)):
        with pytest.raises(ingest_client.IngestServiceError, match="VECTOR_SERVICE_URL"):
            asyncio.run(fn())
    assert upstream["requests"] == []


def test_remote_extractor_is_a_thin_delegation(monkeypatch):
    from chunk_service.vision import RemoteVisionExtractor

    fake = AsyncMock(return_value="# 页")
    monkeypatch.setattr("chunk_service.vision.vision_extract", fake)
    out = asyncio.run(RemoteVisionExtractor().extract_markdown(png=_PNG, page_no=4))
    assert out == "# 页"
    fake.assert_awaited_once_with(_PNG, 4)


def _patch_status(monkeypatch, result):
    import chunk_service.vision as chunk_vision

    fake = AsyncMock(return_value=result) if not isinstance(result, BaseException) else AsyncMock(
        side_effect=result
    )
    monkeypatch.setattr(chunk_vision, "vision_configured", fake)
    return fake


def test_no_downstream_means_no_injection_and_no_call(monkeypatch):
    """没配 vector 地址（单进程部署的常态）：不发 HTTP 也不报错，行为退回今天的占位路径。"""
    from chunk_service.vision import get_vision_extractor

    status_mock = _patch_status(monkeypatch, True)
    monkeypatch.setattr(settings, "vector_service_url", "")
    assert asyncio.run(get_vision_extractor()) is None
    status_mock.assert_not_awaited()


@pytest.mark.parametrize("configured", [True, False])
def test_injection_follows_the_peer_answer(monkeypatch, configured):
    from chunk_service.vision import RemoteVisionExtractor, get_vision_extractor

    monkeypatch.setattr(settings, "vector_service_url", "http://vector-svc:8002")
    _patch_status(monkeypatch, configured)
    out = asyncio.run(get_vision_extractor())
    assert isinstance(out, RemoteVisionExtractor) is configured


def test_peer_unreachable_is_not_read_as_not_configured(monkeypatch):
    """这条是本文件最值钱的断言：“问不出答案”必须往上抛。

    当成“没配”就会把扫描件按占位块切完并提交指纹，之后每次重摄都走复用分支——
    一次对端抖动永久腌成残缺产物。
    """
    from chunk_service.vision import get_vision_extractor

    monkeypatch.setattr(settings, "vector_service_url", "http://vector-svc:8002")
    _patch_status(monkeypatch, ingest_client.IngestServiceError("POST 调用失败"))
    with pytest.raises(ingest_client.IngestServiceError):
        asyncio.run(get_vision_extractor())


# ==================== 6. 装配：只对 pdf 问、失败落在解析段 ====================
def _assembly(monkeypatch, file_type: str, *, configured=True, status_exc=None):
    """只驱动到“装配完成/失败”，不真跑流水线：把解析器工厂与判定都换成替身。"""
    import common.repositories.kb_repo as kb_repo
    from chunk_service import processor as chunk_pipeline

    doc = KbDocument(
        id=1, kb_id=9, name="a.pdf", file_type=file_type, file_path="kb/9/x/a.pdf",
        file_hash="h", file_size=10, status=DocStatus.PENDING, chunk_count=0,
        create_user_id=5, create_by="admin",
    )
    monkeypatch.setattr(
        kb_repo, "KbDocumentRepository",
        Mock(return_value=SimpleNamespace(get_by_id=AsyncMock(return_value=doc))),
    )
    get_extractor = (
        AsyncMock(side_effect=status_exc)
        if status_exc is not None
        else AsyncMock(return_value=_extractor() if configured else None)
    )
    monkeypatch.setattr("chunk_service.vision.get_vision_extractor", get_extractor)
    parser_cls = Mock(return_value=SimpleNamespace(run=AsyncMock()))
    monkeypatch.setattr(chunk_pipeline, "get_parser", parser_cls)
    monkeypatch.setattr(chunk_pipeline, "get_splitter", lambda **kw: Mock())
    monkeypatch.setattr(chunk_pipeline, "ChunkProcessor", Mock(return_value=SimpleNamespace(run=AsyncMock())))
    monkeypatch.setattr("common.core.ingest_client.vector_trigger", lambda: None)
    asyncio.run(chunk_pipeline._run_chunk_with_session(AsyncMock(), 1))
    return doc, parser_cls, get_extractor


def test_assembly_injects_for_pdf(monkeypatch):
    _, parser_cls, get_extractor = _assembly(monkeypatch, "pdf")
    get_extractor.assert_awaited_once()
    assert parser_cls.call_args.kwargs["scan_extractor"] is not None


@pytest.mark.parametrize("file_type", ["txt", "md", "docx"])
def test_assembly_skips_the_call_for_other_formats(monkeypatch, file_type):
    """其余格式没有位图来源：让 vector 的抖动去失败一篇 txt 摄取是凭空新增的耦合。"""
    _, parser_cls, get_extractor = _assembly(monkeypatch, file_type)
    get_extractor.assert_not_awaited()
    assert parser_cls.call_args.kwargs["scan_extractor"] is None


def test_status_failure_lands_on_parse_step(monkeypatch):
    doc, _, _ = _assembly(
        monkeypatch, "pdf",
        status_exc=ingest_client.IngestServiceError("GET 调用失败：对端未起"),
    )
    assert doc.status == DocStatus.FAILED
    assert doc.failed_step == DocStatus.PARSING.value
    assert "对端未起" in doc.error_message


def test_registry_passes_extractor_only_to_pdf():
    """接线断言：工厂参数真的落到 PdfParser._extractor，而不是只在签名上好看。"""
    from chunk_service.parsers import get_parser

    sentinel = _extractor()
    assert get_parser("pdf", scan_extractor=sentinel)._extractor is sentinel
    assert get_parser("pdf")._extractor is None  # 没传等价于旧行为
    assert not hasattr(get_parser("md"), "_extractor")  # 其余格式压根不吃这个注入
