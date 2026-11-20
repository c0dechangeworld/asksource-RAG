"""OpenAI 兼容端点的 URL 拼接：**唯一一份**，校验侧与实发侧都必须从这里取。

起因（现网 404）：同一份 base_url 在两条路径上被拼成了两个 URL。
- 校验侧（embedding_config_service）用容错版：用户照抄厂商文档填 `…/v1/embeddings` 也能过；
- 实发侧（vector_service/embedding）是裸加 `f"{base_url}/embeddings"`：同一个配置就变成
  `…/v1/embeddings/embeddings` → 404，而且 404 属确定性错误快败不重试，直接置文档 failed。
于是出现了最难查的那种故障：**「测试连接」通过，作业却 404**。

为什么单独成模块而不让实发侧去 import 校验侧：那个模块带着端点仓储与 DB service，
适配层（embedding）为了三行字符串拼接去依赖服务层，方向不对；而 common/core 是无 DB 依赖
的公共件层，两边都能干净地依赖它。

规矩：要发 OpenAI 兼容请求的地方，从这里取拼法，别在调用方再写一遍 `+ "/xxx"`。
（LLM 与 VLM 域早期共用 llm_config_service._chat_url 一份，所以没中招；VLM 的消费链路
接进来时按本模块预告的那步把它挪下来了，llm 侧只留一个再导出别名供旧引用。rerank 域
刻意不在本模块：它容忍 /rerank 与 /reranks 两种后缀，与 _join 的单数判据不同义，
搬过来开一份就是新造一次双源。）
"""
from __future__ import annotations


def _join(base_url: str, path: str) -> str:
    """拼 OpenAI 兼容路径，容忍调用方已经把整段路径填进 base_url。

    只做「去首尾空白、去尾斜杠、已以该路径结尾就不再拼」三种规整，不做别的猜测：地址真填错
    时应该让上游那句 404 原文报出来（校验文案里带 resp.text），而不是被我们圆成一个看着
    能通、实际打到别处去的 URL。
    """
    b = base_url.strip().rstrip("/")
    if b.endswith(f"/{path}"):
        return b
    return f"{b}/{path}"


def embeddings_url(base_url: str) -> str:
    """OpenAI 兼容 embeddings 端点。`…/v1` 与 `…/v1/embeddings` 两种填法都收。"""
    return _join(base_url, "embeddings")


def chat_url(base_url: str) -> str:
    """OpenAI 兼容 chat 端点。`…/v1`、`…/v1/`、贴全 `…/chat/completions` 三种填法都收。

    LLM（纯文本校验与问答生成）与 VLM（带图转写）同用这一份：两个域发的是同一个
    路径，拆成两处就是下一处双拼法 404 的候选现场。
    """
    b = base_url.strip().rstrip("/")
    if b.endswith("/chat/completions"):
        return b
    return f"{b}/chat/completions"
