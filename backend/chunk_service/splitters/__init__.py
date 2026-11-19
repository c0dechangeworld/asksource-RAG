"""切分器注册表：策略名 → TextSplitter 工厂。实现落点在 chunk_service（切分只随 chunk 镜像走）。

与 chunk_service/parsers 对称：DocumentParser 把各格式归一成 blocks，TextSplitter 再把 blocks 切成
ChunkDraft。目前只有一种策略（标题感知）；后续可登记定长/递归/语义等，交由编排层按库配置选择。
TextSplitter 抽象与 ChunkDraft/ParsedDocument DTO 定义在 common/core/ingest_contract
（仅用 TYPE_CHECKING 引类型，运行期不反向依赖 common）。
护栏比例等可调参数由 Settings 驱动：本层按文件类型解析（resolve_min_chunk_ratio），
装配侧只透传 doc.file_type，参数不写死在切分器里。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from common.core.config import settings
from chunk_service.splitters.heading_aware import HeadingAwareSplitter

if TYPE_CHECKING:
    from common.core.ingest_contract import TextSplitter

# 已实现策略；recursive/semantic/... 逐个补进来即可
_REGISTRY: dict[str, type["TextSplitter"]] = {
    "heading_aware": HeadingAwareSplitter,
}


def resolve_min_chunk_ratio(file_type: str | None = None) -> float:
    """按文件类型解析碎块护栏比例：覆盖表命中优先，否则回落到全局默认（均由 Settings 配置）。

    键归一化：小写、去前导点（"PPTX"/".pptx" 同效）。放本层而非切分器：文件类型是装配期事实。
    """
    key = (file_type or "").strip().lower().lstrip(".")
    overrides = settings.split_min_chunk_ratio_overrides or {}
    if key and key in overrides:
        return overrides[key]
    return settings.split_min_chunk_ratio


def get_splitter(
    strategy: str = "heading_aware", *, file_type: str | None = None, **kwargs
) -> "TextSplitter":
    """按策略名返回切分器实例；未注册则抛 ValueError（绝不静默兜默认）。

    传 file_type 时自动解析并注入该类型的护栏比例（显式 min_chunk_ratio  kwargs 优先）。
    """
    cls = _REGISTRY.get(strategy)
    if cls is None:
        raise ValueError(f"未实现该切分策略: {strategy!r}（已支持：{sorted(_REGISTRY)}）")
    if file_type is not None and "min_chunk_ratio" not in kwargs:
        kwargs["min_chunk_ratio"] = resolve_min_chunk_ratio(file_type)
    return cls(**kwargs)


def supported_strategies() -> list[str]:
    """当前已登记的策略名列表。"""
    return sorted(_REGISTRY)


__all__ = ["HeadingAwareSplitter", "get_splitter", "resolve_min_chunk_ratio", "supported_strategies"]
