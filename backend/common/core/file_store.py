"""文件存储层抽象：隔离"原始文档文件"的落盘/读取与具体后端(本地盘/OSS)。

设计契约：
- 业务只认 `key`(相对对象路径，如 kb/{kb_id}/{uuid}/{name})，不感知物理位置；换后端不改调用方。
- key 由服务端生成、永不复用，天然避免同名互踩；删除文档/库时按 key 清理实体。
- 全异步接口：本地后端用 run_in_threadpool 包裹阻塞 IO，绝不把整文件读进内存(2C4G 内存紧张，流式分块)。
- 本地形态可告知：`local_path` 让读取方（解析流水线）拿到真实路径直接交给库增量读盘，
  而不是“存储层流式读出 → 上层又拼回整份字节”；无本地形态的后端返回 None，调用方自动降级。
- 后端可插拔：settings.storage_backend 决定实现；当前提供 local，oss 预留注册位。

调用方(上传端点/解析流水线)对本模块的依赖应仅止于 FileStorage 接口，不 import 具体后端。
"""
from __future__ import annotations

import logging
import threading
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from common.core.config import settings

logger = logging.getLogger(__name__)

# 流式分块大小：1MB。写盘/读回都按此切块，内存占用恒定。
DEFAULT_CHUNK_SIZE = 1024 * 1024


class FileStoreError(Exception):
    """文件存储层操作失败（非法 key / 后端不可用 / IO 异常）。"""


class FileStorage(ABC):
    """文件存储后端接口。实现需保证：save 幂等覆盖、delete 缺失静默、读为流式。"""

    @abstractmethod
    async def save(self, key: str, chunks: AsyncIterator[bytes]) -> int:
        """把分块字节流写入 key，返回落盘总字节数。失败应清理半成品、不残留脏文件。"""

    @abstractmethod
    def read_stream(self, key: str, chunk_size: int = DEFAULT_CHUNK_SIZE) -> AsyncIterator[bytes]:
        """按块流式读取 key 内容。key 不存在时迭代首个块抛 FileStoreError。"""

    async def local_path(self, key: str) -> Path | None:
        """key 是否已有可直接 mmap/增量读的本地文件形态；有则给路径，没有给 None。

        解析层靠它把“文件在哪”直接转告底层库（见 DocumentSource.resolve），避开
        “先把整个对象读回内存再喂库”。默认返回 None（远端后端不具备本地形态）；
        oss 等后端将来可以“下到临时文件+用完删”重写本方法，调用方无需改动。
        返回 None 而非报错：缺失/非法都由后续的 read_stream 统一出错误信号。
        """
        return None

    @abstractmethod
    async def delete(self, key: str) -> None:
        """删除 key 对应实体；不存在则静默返回（幂等）。"""

    @abstractmethod
    async def exists(self, key: str) -> bool:
        """判断 key 是否存在。"""


class LocalStorage(FileStorage):
    """本地磁盘后端：把 key 解析到 root_dir 下的相对路径。"""

    def __init__(self, root_dir: str) -> None:
        self._root = Path(root_dir).resolve()

    def _resolve(self, key: str) -> Path:
        """key → root 下的绝对路径，并做越界防护(禁止 ../ 逃逸出 root)。"""
        if not key or key.startswith("/"):
            raise FileStoreError(f"非法 key: {key!r}")
        path = (self._root / key).resolve()
        if path != self._root and self._root not in path.parents:
            raise FileStoreError(f"非法 key(越界): {key!r}")
        return path

    async def save(self, key: str, chunks: AsyncIterator[bytes]) -> int:
        path = self._resolve(key)

        def _open():
            path.parent.mkdir(parents=True, exist_ok=True)
            return open(path, "wb")  # noqa: SIM115 - 句柄在下方按分支显式关闭

        f = await run_in_threadpool(_open)
        total = 0
        try:
            async for chunk in chunks:
                if not chunk:
                    continue
                total += len(chunk)
                await run_in_threadpool(f.write, chunk)
        except Exception:
            await run_in_threadpool(f.close)
            await run_in_threadpool(lambda: path.unlink(missing_ok=True))  # 清半成品
            raise
        await run_in_threadpool(f.close)
        logger.info("本地落盘完成: %s (%d bytes)", path, total)
        return total

    async def read_stream(self, key: str, chunk_size: int = DEFAULT_CHUNK_SIZE) -> AsyncIterator[bytes]:
        path = self._resolve(key)
        if not await self.exists(key):
            raise FileStoreError(f"文件不存在: {key!r}")

        def _open():
            return open(path, "rb")  # noqa: SIM115 - 句柄在 finally 关闭

        f = await run_in_threadpool(_open)
        try:
            while True:
                data = await run_in_threadpool(f.read, chunk_size)
                if not data:
                    break
                yield data
        finally:
            await run_in_threadpool(f.close)

    async def delete(self, key: str) -> None:
        path = self._resolve(key)

        def _rm() -> None:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            else:
                # key 布局 kb/{kb_id}/{uuid}/{name}：一文档一目录，文件删后父目录永不复用，
                # 顺手回收；非空/无权限等 OSError 忽略（不影响删除幂等语义）
                try:
                    path.parent.rmdir()
                except OSError:
                    pass

        await run_in_threadpool(_rm)

    async def exists(self, key: str) -> bool:
        path = self._resolve(key)
        return await run_in_threadpool(path.is_file)

    async def local_path(self, key: str) -> Path | None:
        """本后端天然有本地形态：key 解析后存在则是文件就直给绝对路径。

        不做内容拷贝、不开句柄：仅路径计算 + 一次 is_file（线程池）；调用方拿到路径后
        自行交给解析库，生命周期（读写窗口）也由库自管。不存在返回 None，
        让 read_stream 去报统一的“文件不存在”。
        """
        path = self._resolve(key)
        return path if await run_in_threadpool(path.is_file) else None


_storage: FileStorage | None = None
_lock = threading.Lock()


def _build(backend: str) -> FileStorage:
    if backend == "local":
        return LocalStorage(settings.upload_dir)
    # oss 等后端在此扩展：校验所需凭据配置后返回对应 FileStorage 实现
    raise FileStoreError(f"不支持的存储后端: {backend!r}")


def get_storage() -> FileStorage:
    """懒加载单例存储后端；双重检查加锁防并发重复构建。"""
    global _storage
    if _storage is None:
        with _lock:
            if _storage is None:
                _storage = _build(settings.storage_backend)
                logger.info("文件存储层已初始化: backend=%s", settings.storage_backend)
    return _storage
