"""切分器注册表：策略名 → TextSplitter 工厂。实现落点在 core（外部能力适配层）。

与 core/parsers 对称：DocumentParser 把各格式归一成 blocks，TextSplitter 再把 blocks 切成
ChunkDraft。目前只有一种策略（标题感知）；后续可登记定长/递归/语义等，交由编排层按库配置选择。
TextSplitter 抽象与 ChunkDraft/ParsedDocument DTO 定义在 app/services/document_processor
（仅用 TYPE_CHECKING 引类型，运行期不反向依赖 services）。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.splitters.heading_aware import HeadingAwareSplitter

if TYPE_CHECKING:
    from app.services.document_processor import TextSplitter

# 已实现策略；recursive/semantic/... 逐个补进来即可
_REGISTRY: dict[str, type["TextSplitter"]] = {
    "heading_aware": HeadingAwareSplitter,
}


def get_splitter(strategy: str = "heading_aware") -> "TextSplitter":
    """按策略名返回切分器实例；未注册则抛 ValueError（绝不静默兜默认）。"""
    cls = _REGISTRY.get(strategy)
    if cls is None:
        raise ValueError(f"未实现该切分策略: {strategy!r}（已支持：{sorted(_REGISTRY)}）")
    return cls()


def supported_strategies() -> list[str]:
    """当前已登记的策略名列表。"""
    return sorted(_REGISTRY)


__all__ = ["HeadingAwareSplitter", "get_splitter", "supported_strategies"]
