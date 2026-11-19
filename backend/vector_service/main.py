"""vector 服务 ASGI 入口：`uvicorn vector_service.main:app --host 0.0.0.0 --port 8002`。

依赖子集（未来拆镜像时的切线）：embedding / vector_store(pymilvus) / SQLAlchemy。
**不含 pymupdf4llm、不含 rapidocr、不含 python-docx/pptx/openpyxl**——解析侧的重依赖与
常驻 ~300MB 的 OCR 模型都不该出现在一个只在等 HTTP 的进程里。

本服务不需要知道 chunk / api 的地址：它是链路的终点，只被调、不调人。
"""
from __future__ import annotations

from fastapi import FastAPI

from common.core.service_app import create_service_app
from common.core.ingest_contract import VECTOR_INTERRUPTED_MSG, VECTOR_IN_FLIGHT
from vector_service.routes import router

app: FastAPI = create_service_app(
    title="AskSourceRAG vector",
    router=router,
    in_flight=VECTOR_IN_FLIGHT,
    interrupted_msg=VECTOR_INTERRUPTED_MSG,
)
