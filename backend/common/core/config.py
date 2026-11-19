"""核心配置：通过 pydantic-settings 从环境变量 / .env 读取。"""
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/ 目录：以代码位置为锚点，兼容从任意工作目录启动
BASE_DIR = Path(__file__).resolve().parents[2]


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
    database_url: str = "mysql+aiomysql://root:changeme@localhost:3306/asksource"
    db_echo: bool = False

    # --- JWT / 安全 ---
    # RS256 非对称签名：私钥签发、公钥验证
    jwt_private_key_path: str = "keys/jwt_private.pem"
    jwt_public_key_path: str = "keys/jwt_public.pem"
    jwt_algorithm: str = "RS256"
    # 保留：非 JWT 的其他随机密钥用途（如未来的一次性验证码签名）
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
    milvus_uri: str = ""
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

    # --- 本地 OCR（PDF 混合页内容图分级漏斗的第一级：全量提取文字 + 为 VLM 计数门控）---
    # rapidocr 未安装时自动降级为无 OCR（内容图退回占位块），见 chunk_service/ocr.get_ocr；
    # 2C4G 预算提醒：模型运行时常驻 ~300MB、单核 0.5~2s/图，内存吃紧时置 false 关闭
    ocr_enabled: bool = True
    ocr_min_confidence: float = 0.5     # 低于该置信度的识别行丢弃（装饰纹理乱码会虚增计数、污染 chunk）
    # VLM 升级闸门：内容图 OCR 有效字数 ≥ 此值才值得花钱结构化——
    # 字数高 = 表格/截图类“文字在图里”，结构丢失最重，VLM 增量最大；标签级图仅靠 OCR 文字进检索
    vlm_trigger_min_chars: int = 100

    # --- 切分策略（HeadingAwareSplitter；取舍详见 chunk_service/splitters/heading_aware 模块注释）---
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


@lru_cache
def get_settings() -> Settings:
    """返回带缓存的全局配置单例。"""
    return Settings()


settings = get_settings()
