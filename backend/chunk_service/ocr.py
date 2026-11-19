"""OcrEngine 实现：RapidOCR（onnxruntime 本地推理，分级漏斗的免费第一级）。

定位（配合 chunk_service/parsers/pdf 的内容图流程）：
- OCR 对每张"混合页内容图"全量运行——识别文本直接拼进 IMAGE 块服务检索召回，
  其有效字数同时是 VLM 升级闸门的计数依据（只有文字密集的图才值得付费结构化）。
- 2C4G 预算：rapidocr（3.x，PP-OCRv6 small 模型随 wheel 分发）拉起 onnxruntime +
  opencv-headless，模型常驻约 300MB、实测小图推理 0.5s/图（整页级 1~3s）。因此
  **进程级单例 + 首次 recognize 才加载模型**——只查文档不碰内容图路径的进程
  （API worker 常态）为零成本；摄取进程整个生命周期只加载一次。
  （选型注：旧包 rapidocr-onnxruntime 封顶 Python<3.13，本项目 3.13 只能用继任包 rapidocr。）

降级契约（与 embedding"向量层启用则必须有 key"的显式失败不同）：
OCR 是**增强而非前提**——get_ocr() 在配置关闭或依赖缺失时返回 None，解析器自动
退回旧行为（占位块/全量 VLM），摄取绝不因此失败。
"""
from __future__ import annotations

import logging
import threading

from common.core.config import settings
from common.core.ingest_contract import OcrEngine

logger = logging.getLogger(__name__)


class RapidOcrEngine(OcrEngine):
    """RapidOCR 适配器。模型对象延迟创建（构造本身几乎免费，便于装配期直接注入）。"""

    def __init__(self, *, min_confidence: float | None = None) -> None:
        self._min_conf = (
            settings.ocr_min_confidence if min_confidence is None else min_confidence
        )
        self._impl = None                      # rapidocr_onnxruntime.RapidOCR 实例
        self._lock = threading.Lock()          # 多线程摄取（to_thread）下只加载一次

    def _ensure(self):
        if self._impl is None:
            with self._lock:
                if self._impl is None:  # double-check：锁内再验，避免并发重复载模
                    # 延迟 import：载入即拉起 onnxruntime/cv2（重、秒级），不宜发生在应用启动时
                    from rapidocr import RapidOCR

                    self._impl = RapidOCR()
                    logger.info("RapidOCR 模型已加载（本进程常驻至退出）")
        return self._impl

    def recognize(self, png: bytes) -> str:
        """单图 PNG → 识别文本。低置信行（装饰纹理/抗锯齿噪声）在此过滤，不透给计数闸门。"""
        import cv2
        import numpy as np

        img = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:  # 非法/空位图：视为无文字，不炸流水线
            logger.warning("OCR 输入解码失败（%d 字节），按无文字处理", len(png))
            return ""
        out = self._ensure()(img)  # 同步 CPU 推理；调用方负责移出事件循环
        txts = getattr(out, "txts", None)
        if not txts:
            return ""
        # rapidocr 3.x OCRResult：txts/scores 平行序列（boxes 为四点坐标，本层不消费）
        return "\n".join(
            str(t) for t, s in zip(txts, out.scores) if float(s) >= self._min_conf
        )


# 进程级共享单例：get_parser("pdf") 每次摄取都会调用 get_ocr()，若每次新建实例，
# 模型会随实例反复加载（每本书 300MB×次数），必须在此收口。
_engine: RapidOcrEngine | None = None
_engine_lock = threading.Lock()


def get_ocr() -> OcrEngine | None:
    """装配入口：返回进程级 OCR 引擎，或 None（配置关闭/依赖未装的优雅降级）。"""
    global _engine
    if not settings.ocr_enabled:
        return None
    try:
        import rapidocr  # noqa: F401  只探测可导入性，不触发模型加载
    except ImportError:
        logger.info("本地 OCR 不可用（未安装 rapidocr）：内容图停在占位/整图 VLM 路径")
        return None
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                _engine = RapidOcrEngine()
    return _engine
