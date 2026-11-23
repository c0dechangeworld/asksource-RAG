"""引用来源详情（GET /api/kb/v1/chunks/{id}）：可见性判据与 HTTP 契约。

为什么单独成一个文件：这个端点是**按 ID 取内容**的读口，判据既不是文档详情那套（只认
owner），也不能照抄知识库列表那套——它必须与问答的检索口径对齐（公开库连游客都能查），
否则用户点开自己刚看到的引用会 404，而别人的私有库又从这里漏出去。两侧都值得钉：
1. 服务层：owner / public / team / 游客 / 切片缺失 / 库已删这六种组合各归其位；
2. 路由层：游客不带令牌也**不该 401**（换成 CurrentUser 就会当场打断这条链），
   以及 404 的 detail 一字不差——分开写就成了别人的库号探针。

约定同既有测试：不用 pytest-asyncio，asyncio.run 驱动；仓储全用替身，不连库不联网。
运行（在 backend 目录）：
    python -m pytest tests/test_kb_chunk_detail.py -v
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api_service import deps
from api_service.routes import knowledge as kb_routes
from api_service.services.kb_service import KbError, KnowledgeService
from common.core.database import get_db
from common.models.user import User
from common.schemas.knowledge import ChunkOut
from conftest import make_db_session


def _chunk(kb_id: int = 1, chunk_id: int = 99) -> SimpleNamespace:
    return SimpleNamespace(
        id=chunk_id,
        kb_id=kb_id,
        document_id=7,
        chunk_index=3,
        content="增量备份的第三种形态",
        char_count=10,
        section_path="第 6 章 > 6.1 什么是 Runnable",
        page_start=None,
        page_end=None,
    )


def _kb(owner_id: int = 7, visibility: str = "private") -> SimpleNamespace:
    return SimpleNamespace(id=1, owner_id=owner_id, visibility=visibility)


def _user(uid: int) -> User:
    return User(id=uid, username=f"u{uid}", email="u@x.com", hashed_password="h", is_active=True)


def _service(chunk, kb) -> KnowledgeService:
    """只喂 get_chunk 会用到的两个仓储：切片行与它所属的库行。"""
    svc = KnowledgeService(make_db_session())
    svc.chunks.get_by_id = AsyncMock(return_value=chunk)
    svc.kbs.get_by_id = AsyncMock(return_value=kb)
    return svc


def _read(chunk, kb, user):
    return asyncio.run(_service(chunk, kb).get_chunk(user=user, chunk_id=99))


# ==================== 1. 服务层：谁能读到哪一格 ====================
def test_owner_reads_own_private_chunk():
    chunk = _chunk()
    assert _read(chunk, _kb(owner_id=7, visibility="private"), _user(7)) is chunk


def test_other_user_cannot_read_private_chunk():
    with pytest.raises(KbError) as exc:
        _read(_chunk(), _kb(owner_id=7, visibility="private"), _user(8))
    assert exc.value.code == 404


@pytest.mark.parametrize("visibility", ["private", "team"])
def test_non_public_is_invisible_to_strangers_and_guests(visibility):
    """team 与 private 同格：跨用户可见链路未打通，放开 team 就是替它超前承诺语义。"""
    for who in (_user(8), None):
        with pytest.raises(KbError):
            _read(_chunk(), _kb(owner_id=7, visibility=visibility), who)


@pytest.mark.parametrize("who", [_user(8), None])
def test_public_chunk_is_readable_by_anyone(who):
    """公开库连游客都能检索到（chat_service._guest_scope 就是 list_public），读正文同口径。"""
    chunk = _chunk()
    assert _read(chunk, _kb(owner_id=7, visibility="public"), who) is chunk


def test_owner_still_reads_own_team_chunk():
    chunk = _chunk()
    assert _read(chunk, _kb(owner_id=7, visibility="team"), _user(7)) is chunk


# ==================== 2. 服务层：落空与"落空说得一样" ====================
def test_missing_chunk_short_circuits_before_kb_lookup():
    """切片行都不在（含随文档软删）就不必再去问库：少一次无谓的 SELECT。"""
    svc = _service(None, _kb())
    with pytest.raises(KbError) as exc:
        asyncio.run(svc.get_chunk(user=_user(7), chunk_id=404))
    assert exc.value.code == 404
    svc.kbs.get_by_id.assert_not_awaited()


def test_deleted_kb_denies_even_though_chunk_row_survives():
    """库删了而切片行还在（级联未落到位的窗口）：按无权处理，而不是把正文照给。"""
    with pytest.raises(KbError) as exc:
        _read(_chunk(), None, _user(7))
    assert exc.value.code == 404


def test_all_denials_share_one_detail():
    """不存在、库已删、既非你的也未公开——三种落空一字不差，否则这端点就是别人的库号探针。"""
    cases = [
        lambda: _read(None, _kb(), _user(7)),
        lambda: _read(_chunk(), None, _user(7)),
        lambda: _read(_chunk(), _kb(owner_id=7, visibility="private"), _user(8)),
    ]
    details = set()
    for case in cases:
        with pytest.raises(KbError) as exc:
            case()
        details.add(exc.value.message)
    assert len(details) == 1, details


# ==================== 3. 路由层：进门与形状 ====================
_UNSET = object()  # 哨兵：None 另有语义（显式把可选鉴权钉成游客）


def _client(user: object = _UNSET) -> TestClient:
    """只挂 KB 路由。默认**不旁路任何鉴权依赖**——“游客不 401”验的正是真依赖放人进门
    （无 Bearer 头时 _resolve_user 直接返回 None）；传 None 才是显式钉成游客。"""
    app = FastAPI()
    app.include_router(kb_routes.router, prefix="/api")

    async def _session_override():
        yield make_db_session()

    app.dependency_overrides[get_db] = _session_override
    if user is not _UNSET:
        app.dependency_overrides[deps.get_optional_user] = lambda: user
    return TestClient(app)


def test_route_returns_body_for_guest_on_public_kb(monkeypatch):
    """游客 + 公开库这条路必须通到 200：把 OptionalUser 换成 CurrentUser 就断在这里。"""
    async def _fake(self, *, user, chunk_id):
        assert user is None
        return _chunk(chunk_id=chunk_id)

    monkeypatch.setattr(KnowledgeService, "get_chunk", _fake)
    client = _client()

    resp = client.get("/api/kb/v1/chunks/99")

    assert resp.status_code == 200
    assert resp.json()["content"] == "增量备份的第三种形态"


def test_route_shape_carries_no_document_name(monkeypatch):
    """响应里不该冒出 doc_name：那既是懒加载关系（async 下取它会炸），也与引用快照重复。"""
    async def _fake(self, *, user, chunk_id):
        return _chunk()

    monkeypatch.setattr(KnowledgeService, "get_chunk", _fake)
    client = _client(user=_user(7))

    body = client.get("/api/kb/v1/chunks/99").json()

    assert set(body) == set(ChunkOut.model_fields)
    assert "doc_name" not in body and "document" not in body


def test_route_maps_denial_to_404_with_same_detail(monkeypatch):
    async def _boom(self, *, user, chunk_id):
        raise KbError("引用来源不存在或无权访问", code=404)

    monkeypatch.setattr(KnowledgeService, "get_chunk", _boom)
    client = _client()

    resp = client.get("/api/kb/v1/chunks/99")

    assert resp.status_code == 404
    assert resp.json()["detail"] == "引用来源不存在或无权访问"
