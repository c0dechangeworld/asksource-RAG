"""chunk 服务的路由：接收解析切分作业。只接受内部调用（鉴权在 create_service_app 统一挂）。

完整路径 = /chunk(服务) + /v1(本服务版本) + 端点。刻意不加 settings.api_prefix 那层网关前缀：
这两个服务不经 Nginx、不给前端访问，前缀只是内部服务的自我描述（也省掉网关改名连累）。
"""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, HTTPException, status

# 路径与 common/core/ingest_client.py 的调用侧同源，改一边必须改另一边
router = APIRouter(prefix="/chunk/v1", tags=["chunk"])


@router.post(
    "/documents/{doc_id}/process",
    status_code=status.HTTP_202_ACCEPTED,
    summary="受理解析切分作业（接收即返回）",
)
async def process_document(doc_id: int, background_tasks: BackgroundTasks) -> dict[str, int]:
    """登记作业后立即返回：真正的解析在响应之后的后台作业里跑，内存峰值与请求彻底解耦。

    本服务只读文件存储、只写 MySQL，不碰 Milvus；切分落库后由 ChunkProcessor 自己触发
    vector 服务（那一跳丢失时文档会停在 failed 并带可读原因，用户重摄只补向量）。

    接收时只做最廉价的存在性防御——状态准入（是否已有作业在跑）留给作业体判断：那是
    跨进程读，越靠近执行点越准，放在这里也只是装饰。
    """
    from common.core.database import AsyncSessionLocal
    from common.repositories.kb_repo import KbDocumentRepository
    from chunk_service.processor import run_chunk_pipeline

    async with AsyncSessionLocal() as session:
        if await KbDocumentRepository(session).get_by_id(doc_id) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="文档不存在或已删除"
            )

    background_tasks.add_task(run_chunk_pipeline, doc_id)
    return {"document_id": doc_id}
