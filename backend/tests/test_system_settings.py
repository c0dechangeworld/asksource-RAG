"""系统设置（AI 服务端点配置：嵌入 + LLM）测试：加解密、mask、构造器、两域服务与装配。

覆盖点：
- common.core.crypto：encrypt/decrypt 往返；密文不含明文；坏密文抛 ValueError（不吞 InvalidToken）。
- common.services.system_setting_service.mask_key：常规留前 4 后 4；≤8 位全遮蔽不暴露长度之外的信息。
- build_embedder：缺 key 显式报错；请求体不带 dimensions 字段、尾斜杠 URL 规整。
- require_superuser：非超管 403，超管放行。
- _run_vector_with_session 装配：向量层启用时读选用端点建 embedder；维度不符/未配置显式拦截；
  未启用不读端点表不建 embedder。
- LLM 端点配置：chat URL 拼接宽容度；校验失败不落库/不改库；整包密文往返；
  改地址留 key 续用；首条自动置选用；删选用顺延；悬空回退；回显仅 key masked。
  （选用/顺延/回退等底座语义由 LLM 侧测试统一覆盖，各域共用 EndpointConfigService）
- 嵌入端点配置：embeddings URL 拼接（校验侧与实发侧同源）；实测 dim 随包落库/更新重测；回显 dim；
  两域同库互不串域。
- 重排序端点配置：rerank URL 拼接（容忍贴全 /rerank(s)）；relevance_score 数值校验；
  落包无附带字段；三域同库互不串域（消费链路待检索侧接线，本域只验配置面）。

约定同既有测试：不用 pytest-asyncio，asyncio.run 驱动。
运行（在 backend 目录）：
    python -m pytest tests/test_system_settings.py -v
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from vector_service import vector_store
from vector_service.embedding import build_embedder
from common.core.crypto import decrypt_secret, encrypt_secret
from common.services.system_setting_service import SystemSettingError, mask_key


# ==================== 加解密与 mask ====================
def test_encrypt_decrypt_roundtrip():
    token = encrypt_secret("sk-abcdef123456")
    assert token != "sk-abcdef123456"
    assert "abcdef" not in token  # 密文不含明文片段
    assert decrypt_secret(token) == "sk-abcdef123456"


def test_decrypt_bad_token_raises_valueerror():
    with pytest.raises(ValueError):
        decrypt_secret("not-a-fernet-token")


def test_mask_key_shapes():
    assert mask_key("sk-1abcdefghijw93x") == "sk-1…w93x"
    assert mask_key("12345678") == "•" * 8  # 过短全遮蔽


# ==================== build_embedder 构造 ====================
def test_build_embedder_missing_key_raises():
    with pytest.raises(ValueError, match="API Key"):
        build_embedder(model="m", dim=4, base_url="https://x/v1", api_key="")


def test_embedder_request_body_omits_dimensions(monkeypatch):
    """请求体级验证：不带 dimensions（固定维度模型多发有 400 风险）；尾斜杠 URL 规整。"""
    emb = build_embedder(model="BAAI/bge-m3", dim=1024, base_url="https://x/v1/", api_key="sk-x")
    posts: list[tuple[str, dict]] = []

    async def fake_post(url, headers=None, json=None, **_):
        posts.append((str(url), json))
        return httpx.Response(
            200, request=httpx.Request("POST", url),
            json={"data": [{"index": 0, "embedding": [0.1] * 1024}]},
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=fake_post))
    out = asyncio.run(emb.embed(["hi"]))
    assert len(out) == 1
    assert posts[0][0] == "https://x/v1/embeddings"
    assert "dimensions" not in posts[0][1]
    assert posts[0][1]["model"] == "BAAI/bge-m3"


# ==================== 权限门禁 ====================
def test_require_superuser_blocks_nonsuper():
    from fastapi import HTTPException

    from api_service.deps import require_superuser

    with pytest.raises(HTTPException) as ei:
        asyncio.run(require_superuser(SimpleNamespace(is_superuser=False)))
    assert ei.value.status_code == 403

    ok = SimpleNamespace(is_superuser=True)
    assert asyncio.run(require_superuser(ok)) is ok


# ==================== 装配链路：选用端点注入向量化流水线 ====================
def _patch_repos(monkeypatch, doc, kb):
    docs = AsyncMock()
    docs.get_by_id = AsyncMock(return_value=doc)
    kbs = AsyncMock()
    kbs.get_by_id = AsyncMock(return_value=kb)
    import common.repositories.kb_repo as kb_repo

    monkeypatch.setattr(kb_repo, "KbDocumentRepository", Mock(return_value=docs))
    monkeypatch.setattr(kb_repo, "KnowledgeBaseRepository", Mock(return_value=kbs))
    return docs, kbs


def _assembly_doc():
    from common.models.kb_document import DocStatus, KbDocument

    return KbDocument(
        id=1, kb_id=9, name="a.txt", file_type="txt", file_path="kb/9/x/a.txt",
        file_hash="h", file_size=10, status=DocStatus.PENDING, chunk_count=0,
    )


def _patch_active_endpoint(monkeypatch, ep):
    """桩替选用端点读取（装配函数内部延迟导入自 embedding_config_service，
    patch 类方法即源头生效）。"""
    from common.services.embedding_config_service import EmbeddingConfigService

    mock = AsyncMock(return_value=ep)
    monkeypatch.setattr(EmbeddingConfigService, "get_active_endpoint", mock)
    return mock


def _emb_ep(**kw):
    return {"id": "e1", "label": "主用", "model": "BAAI/bge-m3",
            "base_url": "https://x/v1", "api_key": "sk-k12345678", "dim": 1024, **kw}


def test_assembly_uses_active_endpoint(monkeypatch):
    """向量层启用：装配读选用端点整包（model/地址/key）建 embedder，dim 用库固化值。"""
    from vector_service import processor as vector_pipeline

    doc = _assembly_doc()
    _patch_repos(monkeypatch, doc, SimpleNamespace(embedding_model="BAAI/bge-m3", embedding_dim=1024))
    monkeypatch.setattr(vector_store, "is_enabled", lambda: True)
    _patch_active_endpoint(monkeypatch, _emb_ep())
    spy = Mock(side_effect=ValueError("no embedder"))  # 阻断后续 indexer 装配，落装配失败分支
    monkeypatch.setattr(vector_pipeline, "build_embedder", spy)
    session = AsyncMock()

    asyncio.run(vector_pipeline._run_vector_with_session(session, 1, False))

    spy.assert_called_once_with(
        model="BAAI/bge-m3", dim=1024, base_url="https://x/v1", api_key="sk-k12345678",
    )
    assert doc.status.value == "failed"  # 探针异常仍走既有失败语义，错误透出到文档


def test_assembly_dim_mismatch_blocked(monkeypatch):
    """换错端点（维度与库不符）在装配层显式拦截，而非到首批向量校验才炸。"""
    from vector_service import processor as vector_pipeline

    doc = _assembly_doc()
    _patch_repos(monkeypatch, doc, SimpleNamespace(embedding_model="m", embedding_dim=1024))
    monkeypatch.setattr(vector_store, "is_enabled", lambda: True)
    _patch_active_endpoint(monkeypatch, _emb_ep(dim=512))
    spy = Mock()
    monkeypatch.setattr(vector_pipeline, "build_embedder", spy)

    asyncio.run(vector_pipeline._run_vector_with_session(AsyncMock(), 1, False))

    spy.assert_not_called()
    assert doc.status.value == "failed" and "维度" in doc.error_message


def test_assembly_missing_endpoint(monkeypatch):
    """未配置任何嵌入端点：装配失败原因指向设置页，不静默降级。"""
    from vector_service import processor as vector_pipeline

    doc = _assembly_doc()
    _patch_repos(monkeypatch, doc, SimpleNamespace(embedding_model="m", embedding_dim=1024))
    monkeypatch.setattr(vector_store, "is_enabled", lambda: True)
    _patch_active_endpoint(monkeypatch, None)

    asyncio.run(vector_pipeline._run_vector_with_session(AsyncMock(), 1, False))

    assert doc.status.value == "failed" and "未配置嵌入端点" in doc.error_message


def test_assembly_vector_disabled_skips_endpoint_read(monkeypatch):
    """向量层未启用：不读端点表、不建 embedder（降级只切分落 MySQL 的现状语义不变）。"""
    from vector_service import processor as vector_pipeline

    doc = _assembly_doc()
    _patch_repos(monkeypatch, doc, SimpleNamespace(embedding_model="m", embedding_dim=1024))
    monkeypatch.setattr(vector_store, "is_enabled", lambda: False)
    read = _patch_active_endpoint(monkeypatch, None)
    spy = Mock()
    monkeypatch.setattr(vector_pipeline, "build_embedder", spy)
    # 装配收尾会建 indexer/驱动处理器：本条只验“不读端点不建 embedder”，在这里截断
    monkeypatch.setattr(
        "vector_service.indexer.MilvusVectorIndexer",
        Mock(side_effect=RuntimeError("stop after assembly")),
    )

    asyncio.run(vector_pipeline._run_vector_with_session(AsyncMock(), 1, False))

    read.assert_not_awaited()
    spy.assert_not_called()


# ==================== LLM 端点配置 ====================
from api_service.services import llm_config_service as lcs  # noqa: E402
from api_service.services.llm_config_service import DEFAULT_KEY, ENDPOINT_PREFIX, LlmConfigService  # noqa: E402


class _FakeLlmRepo:
    """内存版 SystemSettingRepository：只撑 LlmConfigService 用到的四个方法。"""

    def __init__(self) -> None:
        self.rows: dict[str, SimpleNamespace] = {}
        self._seq = 0

    async def get(self, key):
        row = self.rows.get(key)
        return row if row is not None and row.del_flag == 0 else None

    async def upsert(self, key, value, *, actor_id, actor_name):
        row = self.rows.get(key)
        if row is None or row.del_flag:
            self._seq += 1
            self.rows[key] = SimpleNamespace(
                setting_key=key, value_encrypted=value, update_time=None,
                del_flag=0, id=self._seq,
            )
        else:
            row.value_encrypted = value
        return self.rows[key]

    async def list_by_prefix(self, prefix):
        rows = [r for r in self.rows.values() if r.setting_key.startswith(prefix) and not r.del_flag]
        return sorted(rows, key=lambda r: r.id)

    async def soft_delete(self, key, *, actor_id, actor_name):
        row = self.rows.get(key)
        if row is None or row.del_flag:
            return False
        row.del_flag = 1
        return True


def _llm_service(monkeypatch, *, validate_ok=True) -> tuple[LlmConfigService, _FakeLlmRepo, list]:
    """构造内存仓储的 svc；validate 缺省打桩为成功并记录调用参数。"""
    svc = LlmConfigService(AsyncMock())
    repo = _FakeLlmRepo()
    svc._repo = repo
    calls: list[dict] = []

    async def _validate(*, base_url, model, api_key):
        calls.append({"base_url": base_url, "model": model, "api_key": api_key})
        if not validate_ok:
            raise lcs.SystemSettingError("端点校验失败（HTTP 401），未保存", 400)

    monkeypatch.setattr(lcs, "validate_chat_endpoint", _validate)
    return svc, repo, calls


def _stored_config(repo: _FakeLlmRepo, eid: str) -> dict:
    return json.loads(decrypt_secret(repo.rows[ENDPOINT_PREFIX + eid].value_encrypted))


def test_chat_url_tolerant_joins():
    assert lcs._chat_url("https://x.cn/v1") == "https://x.cn/v1/chat/completions"
    assert lcs._chat_url("https://x.cn/v1/") == "https://x.cn/v1/chat/completions"
    # 手滑贴全了也不双拼
    assert lcs._chat_url("https://x.cn/v1/chat/completions") == "https://x.cn/v1/chat/completions"


def test_validate_rejects_non_http_scheme():
    with pytest.raises(SystemSettingError) as ei:
        asyncio.run(lcs.validate_chat_endpoint(base_url="ftp://x", model="m", api_key="sk-12345678"))
    assert ei.value.code == 422


def test_validate_http_error_raises_400(monkeypatch):
    """真发请求：401/403 等确定性失败透成「校验未通过、未保存」。"""
    bad = httpx.Response(401, request=httpx.Request("POST", "https://x/chat/completions"), text="denied")
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=lambda *a, **k: bad))
    with pytest.raises(SystemSettingError, match="未保存"):
        asyncio.run(lcs.validate_chat_endpoint(
            base_url="https://x/v1", model="m", api_key="sk-12345678",
        ))


def test_llm_create_encrypts_and_first_becomes_default(monkeypatch):
    svc, repo, calls = _llm_service(monkeypatch)
    eid = asyncio.run(svc.create(
        label=" 主用 ", base_url="https://api.siliconflow.cn/v1/",
        model="DeepSeek-V3", api_key="sk-secret123", actor_id=1, actor_name="admin",
    ))

    cfg = _stored_config(repo, eid)
    assert cfg["api_key"] == "sk-secret123"  # 整包密文可解回明文（消费侧要拿明文出请求）
    assert cfg["label"] == "主用" and cfg["base_url"] == "https://api.siliconflow.cn/v1"  # strip/归一
    assert decrypt_secret(repo.rows[DEFAULT_KEY].value_encrypted) == eid  # 首条自动置默认（默认位存裸 id，非 JSON）
    assert calls == [{"base_url": "https://api.siliconflow.cn/v1", "model": "DeepSeek-V3", "api_key": "sk-secret123"}]


def test_llm_create_validation_failure_not_saved(monkeypatch):
    svc, repo, _ = _llm_service(monkeypatch, validate_ok=False)
    with pytest.raises(SystemSettingError):
        asyncio.run(svc.create(
            label="x", base_url="https://x/v1", model="m", api_key="sk-12345678",
            actor_id=1, actor_name="a",
        ))
    assert repo.rows == {}  # 校验不过绝不留半成品配置


def test_llm_update_keeps_old_key_when_blank(monkeypatch):
    """改地址免重填 key：api_key 置空沿用旧值，且校验用合并后的最终三样。"""
    svc, repo, calls = _llm_service(monkeypatch)
    eid = asyncio.run(svc.create(
        label="a", base_url="https://old/v1", model="m1", api_key="sk-oldkey12345",
        actor_id=1, actor_name="admin",
    ))
    asyncio.run(svc.update(
        eid, label="a", base_url="https://new/v1", model="m2", api_key=None,
        actor_id=1, actor_name="admin",
    ))

    assert _stored_config(repo, eid)["api_key"] == "sk-oldkey12345"
    assert _stored_config(repo, eid)["base_url"] == "https://new/v1"
    assert calls[-1] == {"base_url": "https://new/v1", "model": "m2", "api_key": "sk-oldkey12345"}


def test_llm_update_failure_preserves_old_config(monkeypatch):
    """更新校验不过 → 旧配置原样保留：更新失败不是破坏性操作。"""
    svc, repo, _ = _llm_service(monkeypatch)
    eid = asyncio.run(svc.create(
        label="a", base_url="https://old/v1", model="m1", api_key="sk-oldkey12345",
        actor_id=1, actor_name="admin",
    ))
    # 把 validate 改坏：后续 update 必失败
    async def _fail(*, base_url, model, api_key):
        raise lcs.SystemSettingError("不通", 400)

    monkeypatch.setattr(lcs, "validate_chat_endpoint", _fail)
    with pytest.raises(SystemSettingError):
        asyncio.run(svc.update(
            eid, label="a", base_url="https://bad/v1", model="m1", api_key="sk-new123456",
            actor_id=1, actor_name="admin",
        ))
    assert _stored_config(repo, eid)["base_url"] == "https://old/v1"


def test_llm_delete_default_promotes_next(monkeypatch):
    svc, repo, _ = _llm_service(monkeypatch)
    first = asyncio.run(svc.create(
        label="a", base_url="https://a/v1", model="m", api_key="sk-a12345678",
        actor_id=1, actor_name="admin",
    ))
    second = asyncio.run(svc.create(
        label="b", base_url="https://b/v1", model="m", api_key="sk-b12345678",
        actor_id=1, actor_name="admin",
    ))
    assert asyncio.run(svc._default_id()) == first

    asyncio.run(svc.delete(first, actor_id=1, actor_name="admin"))

    assert asyncio.run(svc._default_id()) == second  # 删默认位→顺延最早剩余
    assert asyncio.run(svc.list_endpoints())[0]["id"] == second


def test_llm_delete_last_clears_default_and_ghost_default_falls_back(monkeypatch):
    svc, repo, _ = _llm_service(monkeypatch)
    eid = asyncio.run(svc.create(
        label="a", base_url="https://a/v1", model="m", api_key="sk-a12345678",
        actor_id=1, actor_name="admin",
    ))
    # 默认位悬空（直指已不存在 id）：get_active_endpoint 回退最早一条
    asyncio.run(svc._set_default_row("ghost", actor_id=1, actor_name="admin"))
    active = asyncio.run(svc.get_active_endpoint())
    assert active is not None and active["id"] == eid

    asyncio.run(svc.delete(eid, actor_id=1, actor_name="admin"))
    assert asyncio.run(svc.get_active_endpoint()) is None  # 最后一条也没了→ None


def test_llm_list_masks_key_only(monkeypatch):
    """回显铁律：key 永远 masked，地址/模型明文（非敏感）。"""
    svc, _, _ = _llm_service(monkeypatch)
    asyncio.run(svc.create(
        label="硅基", base_url="https://api.siliconflow.cn/v1", model="Qwen3-8B",
        api_key="sk-secret12345678", actor_id=1, actor_name="admin",
    ))
    (row,) = asyncio.run(svc.list_endpoints())
    assert row["masked_api_key"] == "sk-s…5678" and "secret" not in row["masked_api_key"]
    assert row["base_url"] == "https://api.siliconflow.cn/v1" and row["model"] == "Qwen3-8B"
    assert row["is_default"] is True


# ==================== 嵌入端点配置 ====================
from common.core.openai_urls import embeddings_url  # noqa: E402
from common.services import embedding_config_service as ecs  # noqa: E402
from common.services.embedding_config_service import EmbeddingConfigService  # noqa: E402


def _emb_service(monkeypatch, *, dim=1024, validate_ok=True):
    """内存仓储的嵌入域 svc；validate 缺省打桩为成功（返回实测 dim）并记录调用。"""
    svc = EmbeddingConfigService(AsyncMock())
    repo = _FakeLlmRepo()  # 仓储桩与 LLM 侧同构，前缀由 svc.prefix 决定
    svc._repo = repo
    calls: list[dict] = []

    async def _validate(*, base_url, model, api_key):
        calls.append({"base_url": base_url, "model": model, "api_key": api_key})
        if not validate_ok:
            raise ecs.SystemSettingError("端点校验失败（HTTP 401），未保存", 400)
        return {"dim": dim}

    monkeypatch.setattr(ecs, "validate_embedding_endpoint", _validate)
    return svc, repo, calls


def test_embeddings_url_tolerant_joins():
    assert embeddings_url("https://x.cn/v1") == "https://x.cn/v1/embeddings"
    assert embeddings_url("https://x.cn/v1/") == "https://x.cn/v1/embeddings"
    # 手滑贴全了也不双拼：厂商文档常直接给 …/v1/embeddings 全地址，照抄就是这种填法
    assert embeddings_url("https://x.cn/v1/embeddings") == "https://x.cn/v1/embeddings"


@pytest.mark.parametrize(
    "base", ["https://x.cn/v1", "https://x.cn/v1/", "https://x.cn/v1/embeddings"],
)
@pytest.mark.parametrize("full_path", [False, True])
def test_embeddings_url_validate_and_run_agree(monkeypatch, base, full_path):
    """不变式：校验侧与跑作业侧对同一个 base_url 必须发出同一个 URL。

    现网 404 的成因是两侧各写一份拼法（校验侧容错、实发侧裸加）：单侧用例永远发现
    不了另一侧写错，于是「测试连接」通过而作业 404。这条把两侧钉成同源，是防复活的护栏。
    full_path 用来模拟用户照抄厂商文档把 /embeddings 也填进地址栏（端点行存的可能是全路径）。
    """
    urls: list[str] = []

    async def fake_post(url, headers=None, json=None, **_):
        urls.append(str(url))
        return httpx.Response(
            200, request=httpx.Request("POST", url),
            json={"data": [{"index": 0, "embedding": [0.0] * 4}]},
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=fake_post))
    base = base.rstrip("/") + "/embeddings" if full_path and not base.endswith("/embeddings") else base

    asyncio.run(ecs.validate_embedding_endpoint(base_url=base, model="m", api_key="sk-12345678"))
    validated = urls[-1]
    asyncio.run(build_embedder(model="m", dim=4, base_url=base, api_key="sk-x").embed(["hi"]))

    # 三个值同一：两侧实发 URL 相等，且都等于公共拼法（等于它才不会又长出第四份实现）
    assert urls[-1] == validated == embeddings_url(base) == "https://x.cn/v1/embeddings"


def test_validate_embedding_parses_dim_and_rejects_bad_shape(monkeypatch):
    """真发请求：向量长度即实测维度；非 OpenAI 兼容形状 400 不保存。"""
    ok = httpx.Response(
        200, request=httpx.Request("POST", "https://x/embeddings"),
        json={"data": [{"index": 0, "embedding": [0.0] * 8}]},
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=lambda *a, **k: ok))
    out = asyncio.run(ecs.validate_embedding_endpoint(
        base_url="https://x/v1", model="m", api_key="sk-12345678",
    ))
    assert out == {"dim": 8}

    weird = httpx.Response(200, request=httpx.Request("POST", "https://x/embeddings"), json={"result": []})
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=lambda *a, **k: weird))
    with pytest.raises(SystemSettingError, match="未保存"):
        asyncio.run(ecs.validate_embedding_endpoint(
            base_url="https://x/v1", model="m", api_key="sk-12345678",
        ))


def test_embedding_create_stores_measured_dim_and_first_active(monkeypatch):
    svc, repo, calls = _emb_service(monkeypatch, dim=1024)
    eid = asyncio.run(svc.create(
        label=" bge ", base_url="https://x/v1/", model="BAAI/bge-m3",
        api_key="sk-secret123", actor_id=1, actor_name="admin",
    ))

    cfg = json.loads(decrypt_secret(repo.rows[ecs.ENDPOINT_PREFIX + eid].value_encrypted))
    assert cfg["dim"] == 1024  # 实测维度随包落库，建库时固化进 kb 的就靠它
    assert cfg["label"] == "bge" and cfg["base_url"] == "https://x/v1"  # strip/归一
    assert decrypt_secret(repo.rows[ecs.DEFAULT_KEY].value_encrypted) == eid  # 首条自动置选用（裸 id）
    assert calls[-1] == {"base_url": "https://x/v1", "model": "BAAI/bge-m3", "api_key": "sk-secret123"}


def test_embedding_validation_failure_not_saved(monkeypatch):
    svc, repo, _ = _emb_service(monkeypatch, validate_ok=False)
    with pytest.raises(SystemSettingError):
        asyncio.run(svc.create(
            label="x", base_url="https://x/v1", model="m", api_key="sk-12345678",
            actor_id=1, actor_name="a",
        ))
    assert repo.rows == {}  # 校验不过绝不留半成品配置


def test_embedding_update_remeasures_dim_and_keeps_blank_key(monkeypatch):
    """更新用合并后三样重校验：dim 取新实测值，key 置空沿用旧值。"""
    svc, repo, _ = _emb_service(monkeypatch, dim=1024)
    eid = asyncio.run(svc.create(
        label="a", base_url="https://x/v1", model="m1", api_key="sk-oldkey12345",
        actor_id=1, actor_name="admin",
    ))

    async def _v2(*, base_url, model, api_key):  # 换模型后维度不同
        return {"dim": 768}

    monkeypatch.setattr(ecs, "validate_embedding_endpoint", _v2)
    asyncio.run(svc.update(
        eid, label="a", base_url="https://y/v1", model="m2", api_key=None,
        actor_id=1, actor_name="admin",
    ))

    cfg = json.loads(decrypt_secret(repo.rows[ecs.ENDPOINT_PREFIX + eid].value_encrypted))
    assert cfg["dim"] == 768 and cfg["api_key"] == "sk-oldkey12345" and cfg["base_url"] == "https://y/v1"


def test_embedding_list_exposes_dim_and_masks_key(monkeypatch):
    svc, _, _ = _emb_service(monkeypatch, dim=1024)
    asyncio.run(svc.create(
        label="bge", base_url="https://x/v1", model="BAAI/bge-m3",
        api_key="sk-secret12345678", actor_id=1, actor_name="admin",
    ))
    (row,) = asyncio.run(svc.list_endpoints())
    assert row["dim"] == 1024 and row["masked_api_key"] == "sk-s…5678"
    assert row["is_default"] is True


def test_embedding_and_llm_domains_isolated(monkeypatch):
    """同库不同域：行前缀与选用位互不串域（分域隔离铁律）。"""
    emb, repo, _ = _emb_service(monkeypatch)
    eid_e = asyncio.run(emb.create(
        label="e", base_url="https://e/v1", model="em", api_key="sk-e12345678",
        actor_id=1, actor_name="a",
    ))
    llm, _, _ = _llm_service(monkeypatch)
    llm._repo = repo  # 共用同一张存储表
    eid_l = asyncio.run(llm.create(
        label="l", base_url="https://l/v1", model="lm", api_key="sk-l12345678",
        actor_id=1, actor_name="a",
    ))

    assert [r["id"] for r in asyncio.run(emb.list_endpoints())] == [eid_e]
    assert [r["id"] for r in asyncio.run(llm.list_endpoints())] == [eid_l]
    assert asyncio.run(emb._default_id()) == eid_e
    assert asyncio.run(llm._default_id()) == eid_l


# ==================== 重排序端点配置 ====================
from api_service.services import rerank_config_service as rcs  # noqa: E402
from api_service.services.rerank_config_service import RerankConfigService  # noqa: E402


def _rr_service(monkeypatch):
    """内存仓储的重排序域 svc；validate 缺省打桩为成功（无附带字段）并记录调用。"""
    svc = RerankConfigService(AsyncMock())
    repo = _FakeLlmRepo()
    svc._repo = repo
    calls: list[dict] = []

    async def _validate(*, base_url, model, api_key):
        calls.append({"base_url": base_url, "model": model, "api_key": api_key})
        return {}

    monkeypatch.setattr(rcs, "validate_rerank_endpoint", _validate)
    return svc, repo, calls


def test_rerank_url_tolerant_joins():
    assert rcs._rerank_url("https://x.cn/v1") == "https://x.cn/v1/rerank"
    assert rcs._rerank_url("https://x.cn/v1/") == "https://x.cn/v1/rerank"
    # 手滑贴全了 /rerank(s) 也不双拼（两种写法都是业界现实形态）
    assert rcs._rerank_url("https://x.cn/v1/rerank") == "https://x.cn/v1/rerank"
    assert rcs._rerank_url("https://x.cn/v1/reranks") == "https://x.cn/v1/reranks"


def test_validate_rerank_parses_results_and_rejects_bad_shape(monkeypatch):
    """真发请求：results[0].relevance_score 必须为数值；坏形状/非数值均 400 不保存。"""
    ok = httpx.Response(
        200, request=httpx.Request("POST", "https://x/rerank"),
        json={"results": [{"index": 0, "relevance_score": 0.91}]},
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=lambda *a, **k: ok))
    out = asyncio.run(rcs.validate_rerank_endpoint(
        base_url="https://x/v1", model="m", api_key="sk-12345678",
    ))
    assert out == {}  # 重排无"实测维度"这类需固化的附带事实

    weird = httpx.Response(200, request=httpx.Request("POST", "https://x/rerank"), json={"data": []})
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=lambda *a, **k: weird))
    with pytest.raises(SystemSettingError, match="未保存"):
        asyncio.run(rcs.validate_rerank_endpoint(
            base_url="https://x/v1", model="m", api_key="sk-12345678",
        ))

    text_score = httpx.Response(
        200, request=httpx.Request("POST", "https://x/rerank"),
        json={"results": [{"index": 0, "relevance_score": "high"}]},
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=lambda *a, **k: text_score))
    with pytest.raises(SystemSettingError, match="relevance_score"):
        asyncio.run(rcs.validate_rerank_endpoint(
            base_url="https://x/v1", model="m", api_key="sk-12345678",
        ))


def test_rerank_create_no_extras_first_active_three_domains_isolated(monkeypatch):
    """落包仅四字段（dim 不许混进重排域）；首条置选用；三域同库互不串域。"""
    svc, repo, _ = _rr_service(monkeypatch)
    eid = asyncio.run(svc.create(
        label=" bge-rerank ", base_url="https://x/v1/", model="BAAI/bge-reranker-v2-m3",
        api_key="sk-secret123", actor_id=1, actor_name="admin",
    ))
    cfg = json.loads(decrypt_secret(repo.rows[rcs.ENDPOINT_PREFIX + eid].value_encrypted))
    assert set(cfg) == {"label", "base_url", "model", "api_key"}
    assert cfg["label"] == "bge-rerank" and cfg["base_url"] == "https://x/v1"  # strip/归一
    assert decrypt_secret(repo.rows[rcs.DEFAULT_KEY].value_encrypted) == eid

    emb, _, _ = _emb_service(monkeypatch)
    emb._repo = repo  # 同一张存储表：嵌入域看不见重排行与选用位
    assert asyncio.run(emb.list_endpoints()) == []
    assert asyncio.run(emb.get_active_endpoint()) is None
    assert (asyncio.run(svc.get_active_endpoint()))["id"] == eid


# ==================== VLM（视觉模型）端点配置 ====================
from common.services import vlm_config_service as vcs  # noqa: E402
from common.services.vlm_config_service import VlmConfigService  # noqa: E402


def _vlm_service(monkeypatch):
    """内存仓储的 VLM 域 svc；validate 缺省打桩为成功（无附带字段）并记录调用。"""
    svc = VlmConfigService(AsyncMock())
    repo = _FakeLlmRepo()
    svc._repo = repo
    calls: list[dict] = []

    async def _validate(*, base_url, model, api_key):
        calls.append({"base_url": base_url, "model": model, "api_key": api_key})
        return {}

    monkeypatch.setattr(vcs, "validate_vlm_endpoint", _validate)
    return svc, repo, calls


def test_validate_vlm_sends_image_and_checks_chat_shape(monkeypatch):
    """真发带图 chat：请求体带 image_url content part；响应 choices[0].message 为对象即通过，坏形状 400。"""
    ok = httpx.Response(
        200, request=httpx.Request("POST", "https://x/chat/completions"),
        json={"choices": [{"message": {"role": "assistant", "content": "red"}}]},
    )
    posted: dict = {}

    async def _post(self, url, **kwargs):
        posted["url"] = url
        posted["json"] = kwargs["json"]
        return ok

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    out = asyncio.run(vcs.validate_vlm_endpoint(
        base_url="https://x/v1", model="qwen-vl", api_key="sk-12345678",
    ))
    assert out == {}  # VLM 无"实测维度"这类需固化的附带事实
    assert posted["url"] == "https://x/v1/chat/completions"
    content = posted["json"]["messages"][0]["content"]
    assert any(part.get("type") == "image_url" for part in content)  # 真的带了图
    assert posted["json"]["model"] == "qwen-vl"

    # 缺 model 时请求体不携带 model 字段（选填契约）
    posted.clear()
    asyncio.run(vcs.validate_vlm_endpoint(
        base_url="https://x/v1", model="", api_key="sk-12345678",
    ))
    assert "model" not in posted["json"]

    weird = httpx.Response(
        200, request=httpx.Request("POST", "https://x/chat/completions"), json={"data": []},
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=lambda *a, **k: weird))
    with pytest.raises(SystemSettingError, match="未保存"):
        asyncio.run(vcs.validate_vlm_endpoint(
            base_url="https://x/v1", model="m", api_key="sk-12345678",
        ))


def test_vlm_create_no_extras_first_active_four_domains_isolated(monkeypatch):
    """落包仅四字段（dim 不许混进 VLM 域）；首条置选用；四域同库互不串域。"""
    svc, repo, _ = _vlm_service(monkeypatch)
    eid = asyncio.run(svc.create(
        label=" qwen-vl ", base_url="https://x/v1/", model="Qwen/Qwen2.5-VL",
        api_key="sk-secret123", actor_id=1, actor_name="admin",
    ))
    cfg = json.loads(decrypt_secret(repo.rows[vcs.ENDPOINT_PREFIX + eid].value_encrypted))
    assert set(cfg) == {"label", "base_url", "model", "api_key"}
    assert cfg["label"] == "qwen-vl" and cfg["base_url"] == "https://x/v1"  # strip/归一
    assert decrypt_secret(repo.rows[vcs.DEFAULT_KEY].value_encrypted) == eid

    emb, _, _ = _emb_service(monkeypatch)
    emb._repo = repo  # 同一张存储表：嵌入域看不见 VLM 行与选用位
    assert asyncio.run(emb.list_endpoints()) == []
    assert asyncio.run(emb.get_active_endpoint()) is None
    assert (asyncio.run(svc.get_active_endpoint()))["id"] == eid


def test_has_any_endpoint_counts_rows_without_decrypting(monkeypatch):
    """存在性与可用性是两个问题：前者不碰密码，后者才能报“解不开”。

    两条断言必须一起看：密文解不开时 get_active_endpoint 回 None（消费侧确实拿不到
    可用端点），而 has_any_endpoint 仍为 True——把 SECRET_KEY 变更这类配置事故在装配
    阶段抹平成“没人配过”，扫描件就会静默停在占位块而不是报错（chunk 无 cryptography，
    它只能问“行在不在”，解不解得开交给真要用它的 vector）。
    """
    svc, repo, _ = _vlm_service(monkeypatch)
    assert asyncio.run(svc.has_any_endpoint()) is False  # 空表：不注入提取器，行为同今日

    asyncio.run(repo.upsert(
        vcs.ENDPOINT_PREFIX + "dead", "这不是 Fernet 密文", actor_id=1, actor_name="admin"
    ))
    assert asyncio.run(svc.get_active_endpoint()) is None
    assert asyncio.run(svc.has_any_endpoint()) is True

    asyncio.run(repo.soft_delete(vcs.ENDPOINT_PREFIX + "dead", actor_id=1, actor_name="admin"))
    assert asyncio.run(svc.has_any_endpoint()) is False  # 软删行不算“配过”
