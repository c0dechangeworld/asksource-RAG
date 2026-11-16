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
    # 统一 URI 契约：lite 填文件路径(如 ./data/milvus_kb.db)，Standalone 填 http://milvus:19530
    milvus_uri: str = ""
    milvus_token: str = ""                  # server 模式 "user:password"；lite 忽略
    milvus_collection_prefix: str = "kb_"    # collection 名 = 前缀 + kb_id

    # --- 文件存储层（原始文档落盘/读取；后端可插拔）---
    storage_backend: str = "local"          # local | oss（后续）；决定 app/core/file_store 的实现
    upload_dir: str = "./data/uploads"      # local 后端根目录；相对路径按 BASE_DIR 解析，容器内为 /app/data/uploads

    # --- 上传防护（单文件大小上限 + 扩展名白名单）---
    upload_max_bytes: int = 50 * 1024 * 1024  # 单文件上限(字节)；0=不限。流式累计超限即中断并清理半成品
    # 逗号分隔、小写去点；解析见 allowed_extension_set。空串=不设限(放行所有已派生类型)。
    upload_allowed_extensions: str = "pdf,doc,docx,ppt,pptx,xls,xlsx,csv,tsv,txt,md,html,htm,json"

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
    def _resolve_milvus_uri(cls, v: str) -> str:
        """lite 文件路径按 BASE_DIR 解析(同 log_dir)，兼容从任意目录启动；
        http(s) URL(Standalone) 与空值(未启用)原样保留。"""
        if not v or v.startswith(("http://", "https://")):
            return v
        p = Path(v)
        return str(p if p.is_absolute() else BASE_DIR / p)


@lru_cache
def get_settings() -> Settings:
    """返回带缓存的全局配置单例。"""
    return Settings()


settings = get_settings()
