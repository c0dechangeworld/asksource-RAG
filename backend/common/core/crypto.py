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

from common.core.config import settings

# ---------- 静态密钥加解密（API key 等敏感明文；存库只落密文，回显永远 masked） ----------
@lru_cache
def _fernet() -> Fernet:
    """由 SECRET_KEY 派生 Fernet 密钥（sha256 → url-safe base64 的 32 字节）。

    可逆所以用加密而非哈希：保存连通性校验需要拿明文调上游 API。
    代价：SECRET_KEY 轮换后存量密文解不开（decrypt_secret 抛错），需超管重填；
    本项目无密钥恢复需求，接受该代价，不另做密钥轮换机制。
    """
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
