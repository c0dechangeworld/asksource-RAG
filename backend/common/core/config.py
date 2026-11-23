"""核心配置：通过 pydantic-settings 从环境变量 / .env 读取。

默认值的取舍规矩（加字段前先看这条，否则又会长出两处维护同值）：
- **稳定项给代码默认值**，backend/.env 不写它——写了就是同值重复，改一处忘另一处的开始；
- **因环境而异 / 含密钥的项**才进 backend/.env（本地）或 compose 注入（部署）；
- 只有"不存在安全默认"的字段（连库串）才设成必填，让漏配在 import 期当场炸，而不是静默连错库。
"""
from functools import lru_cache
import logging
from pathlib import Path
from typing import Any

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/ 目录：以代码位置为锚点，兼容从任意工作目录启动
BASE_DIR = Path(__file__).resolve().parents[2]

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- 应用 ---
    app_name: str = "AskSourceRAG"
    api_prefix: str = "/api"  # 网关统一前缀；服务名与版本在各 router 声明（如 /auth/v1）
    debug: bool = False

    # --- 数据库 ---
    # 唯一必填项（缺字段时报错文案见 _require_deployment_fields）。原先那个
    # "root:changeme@localhost" 的占位默认不是兜底而是隐患：漏配 .env 不会起不来，
    # 而是带着一个假口令去连一个可能真实存在的库，失败点飘到运行期第一条 SQL。
    database_url: str
    db_echo: bool = False

    # --- JWT / 安全 ---
    # RS256 非对称签名：私钥签发、公钥验证
    jwt_private_key_path: str = "keys/jwt_private.pem"
    jwt_public_key_path: str = "keys/jwt_public.pem"
    jwt_algorithm: str = "RS256"
    # 保留：非 JWT 的其他随机密钥用途（如未来的一次性验证码签名）；同时是 Fernet 派生密钥
    # 的来源（common/core/crypto）。刻意**不设成必填**：chunk 服务按设计不注入 SECRET_KEY
    # （它不读任何密文），字段必填会让那个容器直接起不来。占位串的危害改由
    # crypto.ensure_key_configured() 在真正用它的那两个进程（api / vector）启动时拒绝。
    secret_key: str = "please-generate-a-random-secret"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7

    # --- 跨域（开发期前端走 Vite 代理时不触发；直连时需在此白名单）---
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]

    # --- 日志 ---
    log_level: str = "INFO"       # DEBUG / INFO / WARNING / ERROR
    log_dir: str = "logs"         # 相对路径按 BASE_DIR 解析；容器内为 /app/logs

    # --- Milvus 向量层（一库一 collection，懒建）---
    # 空字符串 = 向量层未启用，所有向量操作优雅 no-op（本地纯 MySQL 开发可跑）；
    # URI 必为 Milvus Standalone 的 http(s):// 连接串（milvus-lite 已下线，不再支持文件路径）
    milvus_uri: str = "http://localhost:19530"
    milvus_token: str = ""                  # server 认证 "user:password"；未开认证留空即可
    milvus_collection_prefix: str = "kb_"    # collection 名 = 前缀 + kb_id

    # --- 文件存储层（原始文档落盘/读取；后端可插拔）---
    storage_backend: str = "local"          # local | oss（后续）；决定 common/core/file_store 的实现
    upload_dir: str = "./data/uploads"      # local 后端根目录；相对路径按 BASE_DIR 解析，容器内为 /app/data/uploads

    # --- Embedding（向量层启用时必需）---
    # 地址/模型/密钥均不在配置文件：唯一来源是超管在设置页登记并选用的嵌入端点
    # （system_settings 密文，见 common/services/embedding_config_service）；这里只留调用参数
    embedding_batch_size: int = 10          # 单次请求文本数上限（低于官方批量限制，宁小勿超）
    embedding_timeout_seconds: float = 60.0  # 单次嵌入请求超时；上游拖死时快速失败
    # 瞬时错误重试：仅 429/5xx/网络错误进指数退避；400/401/403 与维度不符等结构性错误快败（重试只白耗配额、拖长作业）
    embedding_retry_max_attempts: int = 3    # 含首次调用；1=关闭重试
    embedding_retry_base_delay: float = 0.5  # 退避上限序列 = base * 2^n（配合 full jitter）
    embedding_retry_max_delay: float = 8.0   # 单次等待封顶（秒）；也封顶上游过大的 Retry-After
    # 单文档内同时 in-flight 的批量请求数：1=串行（一问一答，即历史行为）。>1 走 embedding.py
    # 里长度为 K 的有序窗口——并行发请求，仍按批次顺序交出向量，processor 的检查点/断点续跑契约不变。
    embedding_concurrency: int = 10
    # 进程内**所有文档合计**的 in-flight 请求闸门；0=不设闸（退回“在飞文档数 × K”自由竞争）。
    # 为什么单独立一项：vector 服务是每文档一个 background task，文档之间本来没有并发上限，而上游
    # 配额按 API Key 计——把上面的 K 调大就是 文档数×K 一起打进去，429 从偶发变必撞，退避吃光收益。
    # 信号量按 event loop 各存一份，即每个 uvicorn worker 一份：UVICORN_WORKERS=n 时实际上限≈n×此值。
    # 默认值是“别把限流窗口打穿”的保守量，不是按某家实测配额推的，按自己端点档位调。
    embedding_max_inflight: int = 10

    # --- 混合召回（dense + BM25，原语与端点都在 vector 服务）---
    # 只作用于 POST /vector/v1/bases/{kb_id}/search：两路各取 candidate 条，RRF 融合后留 top_k。
    retrieval_top_k: int = 5           # 送给下游（问答轮）的默认召回数；请求可逐次覆盖
    retrieval_candidate_k: int = 30    # 单路候选集；太小会让 RRF 只看到各自的头部、融合不出信息
    retrieval_rrf_k: int = 60          # RRF 平滑常数（业界默认 60）：越大越不看头部名次的差距
    # api 侧问答那一跳**专门**计时：vector 端点内部还要发一次 query 嵌入请求，
    # 沿用 internal_call_timeout_seconds(10s) 会把冷启动的嵌入调用误判成对端挂了。
    # 触发类调用是毫秒级，检索类是秒级——两者本来就不是一个量级，不该共用一个旋钮。
    retrieval_call_timeout_seconds: float = 30.0

    # --- 多库召回的跨库加权融合（第二次融合，发生在 chat_service 合并层）---
    # 第一次融合在各库内部（Milvus RRFRanker 把 dense+BM25 合成一个 score）。
    # 得分项：该 score 在**库内** min-max 归一到 [0,1]（跨 collection 量级不可比）；
    # RRF 项：候选在本库列表的名次 r → 1/(retrieval_rrf_k + r)。
    # 两项加权求和后排序取 top_k；权重和应为 1（不等的只告警不拦，见 _check_fusion_weights）。
    fusion_score_weight: float = 0.7
    fusion_rrf_weight: float = 0.3

    # --- 重排序（第三次排序：精排，可选层，消费方在 chat_service._rerank）---
    # 只有配置并选用了 rerank 端点才生效：跨库融合先多留一批候选（重排池），取到正文后
    # 按 (query, 正文) 对发 {base}/rerank 一跳，按 relevance_score 重排并截回 retrieval_top_k。
    # 未配置时行为与历史逐字一致（融合序即最终序），失败则回退融合序并随 notices 说明。
    # 池必须比 top_k 大：重排的价值就是从更大候选里挑，池等于 top_k 时无可挑选。
    rerank_candidate_n: int = 20
    # 单跳超时：判别式重排通常亚秒级，10s 已含冷启动余量；不重试（前台同步链路，
    # 重试只拉长首 token，收益不确定），超时即按失败回退。
    rerank_timeout_seconds: float = 10.0

    # --- 问答（对话接口）---
    # 送给 LLM 的历史消息条数上限（不含本轮输入）：按条不按轮是为了实现简单，
    # 代价是开头可能落在半轮的上一条 assistant 回复上——不影响生成，不特地去对齐。
    chat_context_window: int = 8
    # 本轮输入长度闸门：它是直接进 prompt 的文本，不设上限就是拿用户的粘贴
    # 去撞 LLM 上下文窗口（而报出来的是一句看不懂的 400）。
    chat_max_input_chars: int = 4000
    # 游客上行历史的硬顶：游客的多轮上下文由前端从 localStorage 带，不夹就是
    # 一个匿名请求拖着一整本聊天记录进 prompt（本轮不拦限流，先拦住体积）。
    chat_guest_max_messages: int = 20
    # --- 生成的瞬时故障重试（旋钮口径对齐 embedding_retry_*，但判据不同）---
    # 只在**一个 token 都还没吐出来**时重试：半途断流重试会让用户看到重复段落，那比
    # 失败更难解释，所以宁可报错收尾（已产出的正文照样落库）。
    # 401/403/404 一类鉴权与配置错误刻意**不**进重试：密钥填错时重试三次只是把十几秒
    # 的「重试中」糊在一个永远不通的配置上，真正该做的是去设置页改端点。
    llm_retry_max_attempts: int = 3     # 含首次调用；1=关闭重试
    llm_retry_base_delay: float = 3.0   # 等待 = base * 2^(n-1)；不做 jitter（embedding 那边是后台批量，抖动有益；这里是人在前台等，抖动只让体感更乱）
    llm_retry_max_delay: float = 20.0   # 单次等待封顶（秒）

    # --- 本地 OCR（PDF 混合页内容图分级漏斗的第一级：全量提取文字 + 为 VLM 计数门控）---
    # rapidocr 未安装时自动降级为无 OCR（内容图退回占位块），见 chunk_service/ocr.get_ocr；
    # 2C4G 预算提醒：模型运行时常驻 ~300MB、单核 0.5~2s/图，内存吃紧时置 false 关闭
    ocr_enabled: bool = True
    ocr_min_confidence: float = 0.5     # 低于该置信度的识别行丢弃（装饰纹理乱码会虚增计数、污染 chunk）
    # VLM 升级闸门：内容图 OCR 有效字数 ≥ 此值才值得花钱结构化——
    # 字数高 = 表格/截图类“文字在图里”，结构丢失最重，VLM 增量最大；标签级图仅靠 OCR 文字进检索
    vlm_trigger_min_chars: int = 100

    # --- VLM 转写的消费链（实现体在 vector，chunk 经内部 REST 调它；两端超时要成对想）---
    # 一次调用 = 一张整页/候选图，账单按图计。超时分两层是必须的：沿用
    # internal_call_timeout_seconds(10s) 会在对端还在等 VL 首 token 时就掐线。
    vlm_timeout_seconds: float = 60.0       # vector→供应商单次请求（口径对齐校验侧 VL_VALIDATE_TIMEOUT）
    vlm_retry_max_attempts: int = 3         # 含首次；1=关闭重试。只对 429/5xx/网络错误退避（同嵌入层判据）
    vlm_retry_base_delay: float = 2.0       # 等待 = base * 2^(n-1) + full jitter；扫描件动辄上百张图，抖动防同步重试峰
    vlm_retry_max_delay: float = 30.0       # 单次等待封顶，也封顶上游的 Retry-After
    # 单次转写的输出上限：不留空——留空就是把截断风险交给供应商默认值（不少网关默认 512），
    # 整页转写被切断是静默的正文缺失。真碰到 finish_reason=length 时 vector 侧显式报错不返半页。
    vlm_max_output_tokens: int = 4096
    # chunk→vector 那一跳的天花板：必须**大于** vlm_timeout_seconds ×次数 + 退避总和。
    # 短了就是“这边报超时、那边其实已经把一次付费调用发出去了”：账单照付、结果丢掉，
    # 整篇重摄还要再付一遍（解析阶段没有转写缓存，见 docs/ingest-pain-points 挂账清单）
    vlm_call_timeout_seconds: float = 240.0

    # --- 切分策略（HeadingAwareSplitter；取舍详见 chunk_service/splitters/heading_aware 模块注释）---
    # 切片预算（**字符数**，不是 token）：装箱目标。整块装箱允许超冲到 chunk_size*(1+merge_tolerance
    # =0.2) 才下刀，所以实得块长上限≈1800；调这个值等于同时平移所有结块阈值（碎块护栏比例×预算）。
    # 下限夹取不在这里做（刻意不装 validator）：本字段只是真值来源，夹取住在
    # ChunkProcessor（预算 ≥100、overlap ≤ 预算一半）——那里才知道“误配会切成万块碎片白烧 embedding”
    chunk_size: int = 1500
    # 重叠只花在“单个块超预算”的回退切片上（相邻片重叠这么多字符）；常规块之间绝不重叠，
    # 边界都是天然语义边界，块间重叠只会造近重复向量、挤占 top-k 并翻倍 embedding 账单
    chunk_overlap: int = 200
    # 碎块护栏：小节正文未占到预算此比例时，遇 section_path 变化不结块、跨标题继续攒。
    # 0.0=关闭（严格“一 chunk 一主题”硬边界）
    split_min_chunk_ratio: float = 0.3
    # 按文件类型覆盖（JSON 对象，键为小写去点扩展名）：pptx 默认强制硬边界，保住逐页溯源
    split_min_chunk_ratio_overrides: dict[str, float] = {"pptx": 0.0}

    # --- 上传防护（单文件大小上限 + 扩展名白名单）---
    upload_max_bytes: int = 100 * 1024 * 1024  # 单文件上限(字节)；0=不限。流式累计超限即中断并清理半成品
    # 逗号分隔、小写去点；解析见 allowed_extension_set。空串=不设限(放行所有已派生类型)。
    upload_allowed_extensions: str = "pdf,doc,docx,ppt,pptx,xls,xlsx,csv,tsv,txt,md,html,htm,json"

    # --- 摄取内存闸门（解析阶段峰值是文件大小的数倍，见 DocumentSource 注释）---
    # 达到该字节数的文档算“大文档”：进程内限并发解析，小文档不排队、不等大文档。
    # 为什么必须拦：一篇大文档的峰值就能顶到容器 mem_limit，几篇叠加就是 OOM 一起死
    # （服务不可用）而非排队慢（仅延迟）。0=关闭闸门。
    ingest_large_file_bytes: int = 20 * 1024 * 1024
    # **chunk 服务进程内**的大文档并发上限；信号量是进程级的，开 n 个 worker 时
    # 全局峰值≈ n×此值。vector 服务不排队（它在等 HTTP），因此不受此值约束。
    ingest_large_concurrency: int = 1

    # --- 摄取微服务（三服务拓扑：api / chunk / vector，拆分动机见 common/core/ingest_contract）---
    # 地址只在“调用方”需要：api 要能到 chunk，chunk 要能到 vector；vector 无需知道任何人。
    # 留空 = 该跳不存在：chunk_url 空则摄取端点显式报错（静默卡在 pending 比报错难查）；
    # vector_url 空则切分完直接 ready（等价于旧链路里“向量层未启用”的降级语义）。
    chunk_service_url: str = ""
    vector_service_url: str = ""
    # 服务间共享密钥：两个内部服务不对外监听，但一旦被内部误调就是真金白银的 embedding
    # 配额，所以不能只靠“反正是内网”。空 = 不校验（仅适用于本地开发，compose 里必填）。
    internal_api_token: str = ""
    # 触发类调用是“接收即返回”，正常应在毫秒级；上限给到秒级只是为了拖住发布窗口里的对端
    internal_call_timeout_seconds: float = 10.0

    @model_validator(mode="before")
    @classmethod
    def _require_deployment_fields(cls, data: Any) -> Any:
        """必填项缺失时说人话：该设哪个变量、该改哪个文件。

        pydantic 原生的 "Field required" 不会告诉运维该去哪儿补，而这正是漏配 DATABASE_URL
        时最常见的现场（compose 插值漏一行、或本地忘了建 backend/.env）。
        """
        if isinstance(data, dict) and "database_url" not in {str(k).lower() for k in data}:
            raise ValueError(
                "DATABASE_URL 未配置：请设置同名环境变量，或在 backend/.env 补一行"
                "（本地从 backend/.env.example 复制模板；容器里由 docker-compose.yml 注入）"
            )
        return data

    @field_validator("log_dir", mode="after")
    @classmethod
    def _resolve_log_dir(cls, v: str) -> str:
        """相对路径按 BASE_DIR 解析，兼容容器(/app)与本地开发(backend/)。"""
        p = Path(v)
        return str(p if p.is_absolute() else BASE_DIR / p)

    @field_validator("upload_dir", mode="after")
    @classmethod
    def _resolve_upload_dir(cls, v: str) -> str:
        """local 存储根目录按 BASE_DIR 解析(同 log_dir)，兼容从任意目录启动。"""
        p = Path(v)
        return str(p if p.is_absolute() else BASE_DIR / p)

    @field_validator("jwt_private_key_path", "jwt_public_key_path", mode="after")
    @classmethod
    def _resolve_key_path(cls, v: str) -> str:
        """相对路径统一按 BASE_DIR 解析，兼容从项目根或 backend/ 启动。"""
        p = Path(v)
        return str(p if p.is_absolute() else BASE_DIR / p)

    @property
    def allowed_extension_set(self) -> frozenset[str]:
        """把逗号分隔的白名单解析为 frozenset(小写、去点)；空项过滤。空串→空集(调用方视为不设限)。"""
        return frozenset(
            x.strip().lower().lstrip(".")
            for x in self.upload_allowed_extensions.split(",")
            if x.strip()
        )

    @field_validator("milvus_uri", mode="after")
    @classmethod
    def _validate_milvus_uri(cls, v: str) -> str:
        """URI 形态护栏：空(向量层未启用)或 http(s):// 开头；文件路径时代已随 lite 下线。"""
        if v and not v.startswith(("http://", "https://")):
            raise ValueError(f"MILVUS_URI 必须是 http(s):// 连接串（Milvus Standalone），收到: {v!r}")
        return v

    @model_validator(mode="after")
    def _check_fusion_weights(self) -> "Settings":
        """跨库融合权重和应近 1：不为 1 时排序仍正确（两项都是单调同尺度），只是
        “得分占几成”这个说法不再成立。运维调旋钮时手滑（比如 0.7/0.7）靠这条
        在启动日志里显形；刻意只 warn 不 raise——拒启动把配置错升级为服务不可用。
        """
        total = self.fusion_score_weight + self.fusion_rrf_weight
        if abs(total - 1.0) > 1e-6:
            logger.warning(
                "跨库融合权重之和不为 1：fusion_score_weight=%s + fusion_rrf_weight=%s = %s；"
                "排序仍可用，但权重百分比语义不再成立",
                self.fusion_score_weight, self.fusion_rrf_weight, total,
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """返回带缓存的全局配置单例。"""
    return Settings()


settings = get_settings()
