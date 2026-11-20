"""测试前置：给"无默认值"的必填配置项兜一份测试专用 dummy。

为什么需要这个文件：Settings 是 import 期实例化的单例（common/core/config.py 末行），
而 pytest 里**一条用例都不连真库**（AsyncSessionLocal 全被 monkeypatch 成替身）。所以只要
database_url 变成必填，任何没有 backend/.env 的环境（新克隆、CI 的第一步、只想跑解析单测的
同事）都会在 collect 阶段就全红——这不是我们要的"漏配当场炸"，那是给部署侧的。

因此这里的规矩很窄：
- **只在真实来源都没有时才塞 dummy**——.env 文件里有这个键、或进程环境里已有，都算有，
  一律不动（否则 dummy 会赢过 backend/.env，把本地真实配置悄悄换掉）；
- 只兜 `DATABASE_URL` / `SECRET_KEY` 这两项必填项，不去铺全 37 个 knob：稳定项本来就该吃代码默认值；
- dummy 值刻意不写成占位串：SECRET_KEY 的占位串会被 crypto 的启动护栏拒绝（那是设计），
  测试要的是"能跑"，不是"验证漏配"。
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

# backend/.env：与 Settings.model_config.env_file 同一锚点（以本文件位置反推，不依赖 cwd）
_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"

# 测试专用兜底值：形如真配置但绝不指向任何真实资源
_TEST_DEFAULTS = {
    "DATABASE_URL": "mysql+aiomysql://test:test@127.0.0.1:3306/asksource_test",
    "SECRET_KEY": "test-only-secret-key-never-use-in-prod",
}


def _keys_declared_in_env_file() -> set[str]:
    """backend/.env 里已经写了哪些键（注释与空值行也算"写了"，由用户显式表达）。"""
    if not _ENV_FILE.exists():
        return set()
    text = _ENV_FILE.read_text(encoding="utf-8")
    return set(re.findall(r"^\s*([A-Z][A-Z0-9_]*)\s*=", text, re.M))


def _ensure_required_env() -> None:
    declared = _keys_declared_in_env_file()
    for key, dummy in _TEST_DEFAULTS.items():
        if key in os.environ or key in declared:
            continue  # 真实来源优先：dummy 只补"两处都没有"的那种空缺
        os.environ[key] = dummy


_ensure_required_env()


# ==================== AsyncSession 替身（多个用例文件共用）====================
class _NestedCtx:
    """`session.begin_nested()` 的替身：BaseRepository.create/flush 拿它包 SAVEPOINT。"""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def make_db_session() -> MagicMock:
    """不连库的 AsyncSession：同步方法给 MagicMock、只有 awaitable 的换 AsyncMock。

    不能整只交给 AsyncMock：它连 `scalars()` 与 `add()` 这些同步方法也返回协程，
    “await execute(...) 再取 .scalars().all()”这条真实调用链会当场断掉，而不 await
    的 add 会让 side_effect 根本不执行。默认行为配成“查不到行”，没显式桩到的
    仓储调用就自然回空（list → []、get_by_id → None、next_seq → 1）。
    """
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    result.scalar_one_or_none.return_value = None
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    session.commit = AsyncMock()
    session.flush = AsyncMock()
    session.refresh = AsyncMock()
    session.begin_nested = Mock(return_value=_NestedCtx())
    return session
