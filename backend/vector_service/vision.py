"""VisionExtractor 的实现体：图片位图 → Markdown（OpenAI 兼容的带图 chat）。

**为什么住在 vector 而不是 chunk**：契约（common/core/ingest_contract.VisionExtractor）只声明
“谁能把 PNG 变成 Markdown”，实现方需要三样东西——httpx、cryptography（解 system_settings 里
选用端点的 api_key 密文）、以及和 api 同一个 SECRET_KEY。chunk 镜像这三样**一样都没有**，而且是
刻意没有（chunk_service/requirements.txt 头部注释：“本服务既不签发令牌也不读任何密文”）。
vector 服务本来就是这个链路对 AI 供应商的出口（嵌入在那儿），VLM 转写放这里是同一件事的延伸，
于是 chunk 侧只需要一个走内部 REST 的瘦客户端（chunk_service/vision.py）。

与嵌入层刻意对齐的三点（同一套运维直觉只教一次）：
- 错误分类退避：429/5xx/网络错误进指数退避 + full jitter，400/401/403/404 快败不重试——
  密钥填错时重试三次只是把一分钟糊在永远不通的配置上（判据同 embedding._RETRYABLE_STATUS）；
- 参数 None=读 Settings、显式值优先（同 chunk_size / min_chunk_ratio 的分层惯例）；
- 失败一律抛 VisionError 而不是返回空串：静默空转写等于把一页内容凭空抹掉，
  那比整篇失败更难发现（解析层“绝不静默丢页”的同一条底线）。

page_no 只进日志与错误文案，**不进提示词**：整页转写里“第几页”不是页面内容，写进去会诱导
模型在 Markdown 里凭空补一个页标题，污染后面 md_lines_to_blocks 的标题栈。
"""
from __future__ import annotations

import asyncio
import base64
import logging
import random

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from common.core.config import settings
from common.core.ingest_contract import VisionExtractor
from common.core.openai_urls import chat_url

logger = logging.getLogger(__name__)

# 与 vector_service/embedding.py 的 _RETRYABLE_STATUS 同判据（那边是按实测结果定下来的表）：
# 限流与网关瞬时故障可重试，鉴权/配置/维度这类确定性错误快败
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

# 转写提示词：目标是“可检索的结构”，不是“给人看的摘要”。第 2/3 条是防线——模型爱概括、
# 爱翻译、爱把看不清的字猜成一个像样的词，那三种产物都会静默改变索引内容而下游无从察觉。
_PROMPT = (
    "把这张图片里全部可见内容转写为 Markdown。要求：\n"
    "1) 表格用 GFM 管道表；标题按字号/加粗程度映射为 #..######；列表用 - 或 1.\n"
    "2) 逐字保留数字、单位、代码、路径与专有名词；不翻译、不改写、不概括、不补全\n"
    "3) 看不清的字符按可见形态照抄，不要猜测\n"
    "4) 只输出 Markdown 正文本身，不要 ``` 包裹，不要任何前后缀说明\n"
    "5) 图中没有文字时，用一句话描述其内容即可"
)


class VisionError(RuntimeError):
    """VLM 转写失败（上游不可用、鉴权不符、响应形状异常、输出被截断）。"""


def _content_to_text(content: object) -> str:
    """choices[0].message.content → 纯 Markdown 串。

    OpenAI 兼容口径下它是字符串，但带图模型里有相当一部分按 content parts 返回
    （[{"type":"text","text":...}]），只认字符串就会对这些端点报“形状异常”。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
        ]
        return "\n".join(x for x in parts if x)
    return ""


class OpenAICompatVisionExtractor(VisionExtractor):
    """一条 OpenAI 兼容 chat 端点 = 一个提取器；供应商差异落在端点配置，不落在代码。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "",
        timeout: float | None = None,
        retry_max_attempts: int | None = None,
        retry_base_delay: float | None = None,
        retry_max_delay: float | None = None,
        max_output_tokens: int | None = None,
    ) -> None:
        self._base_url = base_url
        self._api_key = api_key
        self._model = model
        # None=读 Settings 的惯例：构造里不留字面量，否则同一个旋钮两处真值
        self._timeout = timeout if timeout is not None else settings.vlm_timeout_seconds
        self._retry_max_attempts = (
            retry_max_attempts if retry_max_attempts is not None
            else settings.vlm_retry_max_attempts
        )
        self._retry_base_delay = (
            retry_base_delay if retry_base_delay is not None else settings.vlm_retry_base_delay
        )
        self._retry_max_delay = (
            retry_max_delay if retry_max_delay is not None else settings.vlm_retry_max_delay
        )
        self._max_output_tokens = (
            max_output_tokens if max_output_tokens is not None
            else settings.vlm_max_output_tokens
        )

    async def extract_markdown(self, *, png: bytes, page_no: int) -> str:
        """单图 PNG → Markdown。整页与候选图共用同一条提示词（结构诉求一致）。"""
        payload: dict = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64,"
                                + base64.b64encode(png).decode("ascii")
                            },
                        },
                        {"type": "text", "text": _PROMPT},
                    ],
                }
            ],
            # 显式给上限而不是留空：留空就是把截断风险交给供应商默认值（不少网关默认 512），
            # 整页转写被切断是**静默**的正文缺失。真被这个值切断时下面会显式报错。
            "max_tokens": self._max_output_tokens,
            "stream": False,
        }
        if self._model:  # model 选填：自建/代理端点常不需模型名
            payload["model"] = self._model

        resp = await self._post(payload, page_no)
        try:
            body = resp.json()
            choice = body["choices"][0]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise VisionError(
                f"VLM 响应不是 OpenAI 兼容 chat 格式（页 {page_no}）：{exc} "
                f"{resp.text[:200]}".strip()
            ) from exc
        # 截断单独判、且报错而不是返回半页：finish_reason 是唯一能说“这页没转完”的字段
        if choice.get("finish_reason") == "length":
            raise VisionError(
                f"第 {page_no} 页转写输出被 max_tokens 截断（{self._max_output_tokens}）："
                f"调大 VLM_MAX_OUTPUT_TOKENS 后重新摄取"
            )
        text = _content_to_text((choice.get("message") or {}).get("content")).strip()
        if not text:
            # 空白转写与“这页确实没字”不可区分，而后者在本漏斗里几乎不存在（无字图早在
            # 路由/筛选阶段就被拦掉了）——当成失败处理比当成功收下安全
            raise VisionError(f"第 {page_no} 页视觉转写返回空内容")
        return text

    async def _post(self, payload: dict, page_no: int) -> httpx.Response:
        """发一次并处理瞬时错误退避；环外只管解析，判据与 embedding._embed_batch 同构。"""
        attempt = 0
        while True:
            attempt += 1
            resp: httpx.Response | None = None
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.post(
                        chat_url(self._base_url),
                        headers={"Authorization": f"Bearer {self._api_key}"},
                        json=payload,
                    )
            except httpx.TransportError as exc:
                if attempt >= self._retry_max_attempts:
                    raise VisionError(
                        f"VLM 调用失败（页 {page_no}，网络错误重试 {attempt} 次）: {exc!r}"
                    ) from exc
            if resp is not None and resp.status_code not in _RETRYABLE_STATUS:
                break  # 2xx 成功，或 400/401/403/404：交给下面统一报错，重试它们没意义
            if attempt >= self._retry_max_attempts:
                detail = f"HTTP {resp.status_code}: {resp.text[:200]}" if resp else "网络错误"
                raise VisionError(f"VLM 调用失败（页 {page_no}，重试 {attempt} 次仍不可用，{detail}）")
            await asyncio.sleep(self._backoff_delay(attempt, resp))

        assert resp is not None  # 能跳出循环的必是已拿到 resp 的路径
        if resp.status_code // 100 != 2:
            raise VisionError(f"VLM 调用失败（页 {page_no}，HTTP {resp.status_code}）：{resp.text[:200]}")
        return resp

    def _backoff_delay(self, attempt: int, resp: httpx.Response | None) -> float:
        """Retry-After 优先（数值形，封顶 retry_max_delay），否则指数上限 + full jitter。

        抖动在这里比嵌入层更要紧：一份上百页的扫描件是上百次串行调用，撞上同一个限流窗口时
        没有抖动就会把整篇的重试挤成一列同时打回去。
        """
        if resp is not None and resp.status_code == 429:
            try:
                return min(float(resp.headers["Retry-After"]), self._retry_max_delay)
            except (KeyError, TypeError, ValueError):
                pass  # 无该头或非数值，落到指数退避
        ceiling = min(self._retry_base_delay * 2 ** (attempt - 1), self._retry_max_delay)
        return random.uniform(0.0, ceiling)


def build_extractor(*, base_url: str, model: str, api_key: str) -> VisionExtractor:
    """由解密后的端点整包构造提取器；本层不查库（取库职责在调用方，同 build_embedder）。"""
    if not api_key:
        raise VisionError("选用的 VLM 端点缺少 API Key，请在“设置 → AI 服务配置”重新填写")
    return OpenAICompatVisionExtractor(base_url=base_url, model=model, api_key=api_key)


async def build_extractor_for_use(session: AsyncSession) -> VisionExtractor:
    """读当前选用的 VLM 端点并构造提取器；未配置显式抛错，不静默返回 None。

    “没配 VLM”这件事的判定发生在装配侧（chunk 的 has_any_endpoint，那里连密文都不解），
    所以走到这里还拿不到端点=选用位被删空/密文解不开这类**配置事故**，必须报出来：
    静默返回 None 会让整篇扫描件按“没有这页”继续入库。
    每图一次构造的代价是一次按前缀的 SELECT——相对一次几秒到几十秒的 VLM 调用可以忽略，
    换来的是“超管刚换了端点，下一张图就用新的”，不必重启进程。
    """
    from common.services.vlm_config_service import VlmConfigService

    ep = await VlmConfigService(session).get_active_endpoint()
    if ep is None:
        raise VisionError(
            "未配置 VLM 端点：请管理员在“设置 → AI 服务配置”登记并选用后重新摄取"
        )
    return build_extractor(
        base_url=ep["base_url"], model=ep.get("model") or "", api_key=ep.get("api_key") or ""
    )
