"""api 服务（8000）：对话 + 后台 CRUD + 鉴权，也是唯一跑 alembic 迁移的进程。

它**不跑摄取流水线**：解析切分转 chunk_service、向量化入库转 vector_service（HTTP 只传 ID，
接收即 202），Milvus 的读写出口也收敛到 vector_service。因此这个镜像不装 pymilvus，也不装
解析/OCR 依赖（见 api_service/requirements.txt）。
"""