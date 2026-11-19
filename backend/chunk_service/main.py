"""chunk 服务 ASGI 入口：`uvicorn chunk_service.main:app --host 0.0.0.0 --port 8001`。

依赖子集（chunk 镜像的切线）：parsers / splitters / ocr / file_store / SQLAlchemy。
**不含 pymilvus、不含 embedding 调用**——本模块的 import 链一旦把它们带进来，chunk 镜像
就瘦不下去，而这是拆分收益的一半。装配函数因此都放在 processor 里按调用点延迟
import，新增顶层 import 前先看它会不会把向量侧拖进来。
"""
from __future__ import annotations

from fastapi import FastAPI

from chunk_service.routes import router
from common.core.service_app import create_service_app
from common.core.ingest_contract import CHUNK_INTERRUPTED_MSG, CHUNK_IN_FLIGHT

app: FastAPI = create_service_app(
    title="AskSourceRAG chunk",
    router=router,
    in_flight=CHUNK_IN_FLIGHT,
    interrupted_msg=CHUNK_INTERRUPTED_MSG,
)
