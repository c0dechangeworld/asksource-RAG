"""静态密钥加解密（Fernet）：API key 这类敏感明文，存库只落密文，回显永远 masked。

从原 api_service/security.py 拆出来（它把 Argon2 哈希、JWT 令牌、Fernet 三件事揉在一个模块），
因为"代存第三方密钥"和"用户令牌"根本不是一件事：
- 本模块 api 与 vector 两个服务都要用——vector 装配 embedder 时要解出 system_settings 里的
  端点 api_key 密文，所以它留在 common，两边各自 import 自己需要的那一半；
- Argon2 密码哈希与 JWT 签发/校验只属 api 服务，那些依赖（argon2-cffi / PyJWT）绝不该出现
  在 chunk / vector 镜像的 requirements 里。拆成三镜像后，"顺手 import 一下 security"就是
  整包依赖泄漏，所以宁肯两个模块。
"""
from __future__ import annotations

import base64
import hashlib
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from common.core.config import Settings, settings


def ensure_key_configured() -> None:
    """启动期护栏：SECRET_KEY 还是"不能真用来派生密钥"的形态就拒绝起服务。

    为什么不在 Settings 里把 secret_key 设成必填：chunk 服务按设计不注入 SECRET_KEY（它不读
    任何密文），字段必填会让那个容器直接起不来。所以把判据放在**真正用它的那两个进程**：
    api 与 vector 各自的入口调本函数一次（compose 对这两边已经是 `${SECRET_KEY:?}` 强校验，
    这里兜住的是本地开发忘写 backend/.env 那条路）。

    占位串不写第二份字面量：直接从 Settings 的字段默认值取，避免"改一处忘另一处"。
    """
    current = settings.secret_key.strip()
    placeholder = Settings.model_fields["secret_key"].default
    if not current:
        raise RuntimeError(
            "SECRET_KEY 未配置（空值）：AI 服务配置里的 api_key 无法加解密。"
            "请设置同名环境变量或写入 backend/.env"
        )
    if current == placeholder:
        raise RuntimeError(
            "SECRET_KEY 仍是代码里的占位串，不能用来派生 Fernet 密钥："
            "请在环境变量或 backend/.env 里换成随机值（任意长度，建议 ≥32 字节）。"
            "注意之后轮换会让存量 api_key 密文解不开，需超管重填"
        )


# ---------- 静态密钥加解密（API key 等敏感明文；存库只落密文，回显永远 masked） ----------
@lru_cache
def _fernet() -> Fernet:
    """由 SECRET_KEY 派生 Fernet 密钥（sha256 → url-safe base64 的 32 字节）。

    可逆所以用加密而非哈希：保存连通性校验需要拿明文调上游 API。
    代价：SECRET_KEY 轮换后存量密文解不开（decrypt_secret 抛错），需超管重填；
    本项目无密钥恢复需求，接受该代价，不另做密钥轮换机制。
    """
    ensure_key_configured()   # 直调路径（不经服务入口，如脚本）也要挡住占位密钥
    key = base64.urlsafe_b64encode(hashlib.sha256(settings.secret_key.encode()).digest())
    return Fernet(key)


def encrypt_secret(plaintext: str) -> str:
    """加密待存库的密钥类明文，返回可存 TEXT 的 str。"""
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt_secret(token: str) -> str:
    """解密；篡改/密钥变更都表现为 InvalidToken → 抛 ValueError（调用方当作未配置处理）。"""
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise ValueError("密钥解密失败（SECRET_KEY 可能已变更，需重新填写）") from exc
