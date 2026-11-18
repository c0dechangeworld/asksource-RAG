"""系统设置（超管前端填写 API Key）测试：加解密、mask、provider 构造、服务与装配链路。

覆盖点：
- core.security：encrypt/decrypt 往返；密文不含明文；坏密文抛 ValueError（不吞 InvalidToken）。
- mask_key：常规留前 4 后 4；≤8 位全遮蔽不暴露长度之外的信息。
- get_embedder("siliconflow:...")：显式 api_key 覆盖 .env；缺 key 显式报错；bge 固定维度
  不发 dimensions 字段（请求体级验证）。
- SystemSettingService：put 校验通过才落库（审计字段=操作人、commit）；坏 key 不存；
  未接入 provider 拒；get_key_status 三态（未配置/正常/密文解不开）；get_embedder_api_key。
- require_superuser：非超管 403，超管放行。
- _run_with_session 装配：向量层启用时读 DB key 注入 get_embedder；未启用不读库不建 embedder。

约定同既有测试：不用 pytest-asyncio，asyncio.run 驱动。
运行（在 backend 目录）：
    python -m pytest tests/test_system_settings.py -v
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.core import vector_store
from app.core.config import settings
from app.core.embedding import get_embedder
from app.core.security import decrypt_secret, encrypt_secret
from app.services.system_setting_service import (
    KEY_PREFIX,
    SystemSettingError,
    SystemSettingService,
    mask_key,
)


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


# ==================== siliconflow provider 构造 ====================
def test_siliconflow_embedder_uses_injected_key_over_env(monkeypatch):
    monkeypatch.setattr(settings, "siliconflow_api_key", "")
    emb = get_embedder("siliconflow:BAAI/bge-m3", api_key="sk-from-db")
    assert emb._api_key == "sk-from-db"
    assert emb._base_url == settings.siliconflow_base_url
    assert emb._send_dimensions is False  # bge 固定维度，多发 dimensions 有 400 风险


def test_siliconflow_missing_key_raises(monkeypatch):
    monkeypatch.setattr(settings, "siliconflow_api_key", "")
    with pytest.raises(ValueError, match="硅基流动 API Key 未配置"):
        get_embedder("siliconflow:BAAI/bge-m3")


def test_siliconflow_request_body_omits_dimensions(monkeypatch):
    """send_dimensions=False 落到请求体：无 dimensions 字段，model 为冒号后原名。"""
    emb = get_embedder("siliconflow:BAAI/bge-m3", api_key="sk-x")
    posts: list[dict] = []

    async def fake_post(url, headers=None, json=None, **_):
        posts.append(json)
        return httpx.Response(
            200, request=httpx.Request("POST", url),
            json={"data": [{"index": 0, "embedding": [0.1] * 1024}]},
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=fake_post))
    out = asyncio.run(emb.embed(["hi"]))
    assert len(out) == 1
    assert "dimensions" not in posts[0]
    assert posts[0]["model"] == "BAAI/bge-m3"


# ==================== SystemSettingService ====================
def _service_with_repo() -> tuple[SystemSettingService, SimpleNamespace]:
    """session 用 AsyncMock（commit 可断言），repo 用桩替掉 ORM 查询。"""
    session = AsyncMock()
    svc = SystemSettingService(session)
    repo = SimpleNamespace(get=AsyncMock(), upsert=AsyncMock())
    svc._repo = repo
    return svc, repo


def test_put_api_key_validates_then_encrypts_and_stores(monkeypatch):
    svc, repo = _service_with_repo()
    embed_calls: list[str] = []

    def _record_embed(texts):
        embed_calls.extend(texts)
        return asyncio.sleep(0)  # 占位 coroutine：满足 await 不真等

    fake = Mock()
    fake.embed = Mock(side_effect=_record_embed)
    # put_api_key 内部延迟导入自 core.embedding，patch 源头模块
    monkeypatch.setattr("app.core.embedding.get_embedder", lambda m, *, api_key=None: fake)
    masked = asyncio.run(
        svc.put_api_key("SiliconFlow ", "  sk-abcdef123456  ", actor_id=7, actor_name="admin")
    )

    assert masked == "sk-a…3456"
    assert embed_calls == ["ping"]  # 实发最小连通性校验
    key, cipher = repo.upsert.await_args.args
    assert key == KEY_PREFIX + "siliconflow"  # provider 归一：strip + lower
    assert decrypt_secret(cipher) == "sk-abcdef123456"  # 落库的是可解密密文，非明文
    kw = repo.upsert.await_args.kwargs
    assert (kw["actor_id"], kw["actor_name"]) == (7, "admin")


def test_put_api_key_bad_validation_not_stored(monkeypatch):
    svc, repo = _service_with_repo()
    monkeypatch.setattr(
        "app.core.embedding.get_embedder",
        Mock(side_effect=RuntimeError("HTTP 401 invalid key")),
    )
    with pytest.raises(SystemSettingError) as ei:
        asyncio.run(svc.put_api_key("siliconflow", "sk-wrong-key", actor_id=1, actor_name="a"))
    assert ei.value.code == 400
    assert "未保存" in ei.value.message
    repo.upsert.assert_not_awaited()  # 校验失败绝不落库


def test_put_api_key_too_short_rejected():
    svc, repo = _service_with_repo()
    with pytest.raises(SystemSettingError) as ei:
        asyncio.run(svc.put_api_key("siliconflow", "short", actor_id=1, actor_name="a"))
    assert ei.value.code == 422
    repo.upsert.assert_not_awaited()


def test_put_api_key_unknown_provider_rejected():
    svc, repo = _service_with_repo()
    with pytest.raises(SystemSettingError, match="未接入"):
        asyncio.run(svc.put_api_key("openai", "sk-somekey123", actor_id=1, actor_name="a"))
    repo.upsert.assert_not_awaited()


def test_get_key_status_three_states():
    svc, repo = _service_with_repo()

    repo.get.return_value = None
    assert asyncio.run(svc.get_key_status("siliconflow")) == (None, None)

    row = SimpleNamespace(value_encrypted=encrypt_secret("sk-abcdef123456"), update_time=None)
    repo.get.return_value = row
    masked, _ = asyncio.run(svc.get_key_status("siliconflow"))
    assert masked == "sk-a…3456"

    repo.get.return_value = SimpleNamespace(value_encrypted="坏密文", update_time=None)
    masked, _ = asyncio.run(svc.get_key_status("siliconflow"))
    assert "无法解密" in masked and "重新填写" in masked  # 引导重填而非报错


def test_get_embedder_api_key_returns_plaintext_or_none():
    svc, repo = _service_with_repo()

    repo.get.return_value = None
    assert asyncio.run(svc.get_embedder_api_key("siliconflow:BAAI/bge-m3")) is None

    repo.get.return_value = SimpleNamespace(value_encrypted=encrypt_secret("sk-db-key"))
    assert asyncio.run(svc.get_embedder_api_key("siliconflow:BAAI/bge-m3")) == "sk-db-key"

    repo.get.return_value = SimpleNamespace(value_encrypted="坏密文")
    # 解密失败 → None：让 builder 落 .env 兜底/显式报错，坏状态不在半途吞
    assert asyncio.run(svc.get_embedder_api_key("siliconflow:BAAI/bge-m3")) is None


# ==================== 权限门禁 ====================
def test_require_superuser_blocks_nonsuper():
    from fastapi import HTTPException

    from app.api.deps import require_superuser

    with pytest.raises(HTTPException) as ei:
        asyncio.run(require_superuser(SimpleNamespace(is_superuser=False)))
    assert ei.value.status_code == 403

    ok = SimpleNamespace(is_superuser=True)
    assert asyncio.run(require_superuser(ok)) is ok


# ==================== 装配链路：DB key 注入摄取 ====================
def _patch_repos(monkeypatch, doc, kb):
    docs = AsyncMock()
    docs.get_by_id = AsyncMock(return_value=doc)
    kbs = AsyncMock()
    kbs.get_by_id = AsyncMock(return_value=kb)
    import app.repositories.kb_repo as kb_repo

    monkeypatch.setattr(kb_repo, "KbDocumentRepository", Mock(return_value=docs))
    monkeypatch.setattr(kb_repo, "KnowledgeBaseRepository", Mock(return_value=kbs))
    return docs, kbs


def _assembly_doc():
    from app.models.kb_document import DocStatus, KbDocument

    return KbDocument(
        id=1, kb_id=9, name="a.txt", file_type="txt", file_path="kb/9/x/a.txt",
        file_hash="h", file_size=10, status=DocStatus.PENDING, chunk_count=0,
    )


def test_assembly_injects_db_key_into_embedder(monkeypatch):
    """向量层启用：装配读 DB key 并显式传给 get_embedder（超管填写优先于 .env）。"""
    from app.services import document_processor as dp

    doc = _assembly_doc()
    _patch_repos(monkeypatch, doc, SimpleNamespace(embedding_model="siliconflow:BAAI/bge-m3", embedding_dim=1024))
    monkeypatch.setattr(vector_store, "is_enabled", lambda: True)

    spy = Mock(side_effect=ValueError("no embedder"))  # 阻断后续 MilvusChunkIndexer，落装配失败分支
    monkeypatch.setattr(dp, "get_embedder", spy)
    key_spy = AsyncMock(return_value="sk-from-db")
    monkeypatch.setattr(SystemSettingService, "get_embedder_api_key", key_spy)
    session = AsyncMock()

    asyncio.run(dp._run_with_session(session, 1))

    assert key_spy.await_args.args == ("siliconflow:BAAI/bge-m3",)
    spy.assert_called_once_with("siliconflow:BAAI/bge-m3", api_key="sk-from-db")
    assert doc.status.value == "failed"  # 注入后仍走既有失败语义，错误透出到文档


def test_assembly_vector_disabled_skips_key_lookup(monkeypatch):
    """向量层未启用：不查 key 表、不建 embedder（降级只切分落 MySQL 的现状语义不变）。"""
    from app.services import document_processor as dp

    doc = _assembly_doc()
    _patch_repos(monkeypatch, doc, SimpleNamespace(embedding_model="siliconflow:BAAI/bge-m3", embedding_dim=1024))
    monkeypatch.setattr(vector_store, "is_enabled", lambda: False)

    get_key = AsyncMock()
    monkeypatch.setattr(SystemSettingService, "get_embedder_api_key", get_key)
    spy = Mock(side_effect=ValueError("stop after assembly probe"))
    monkeypatch.setattr(dp, "get_embedder", spy)

    asyncio.run(dp._run_with_session(AsyncMock(), 1))

    get_key.assert_not_awaited()
    spy.assert_not_called()
