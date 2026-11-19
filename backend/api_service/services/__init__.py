"""api 服务的业务编排：认证、知识库 CRUD、LLM / rerank 端点配置。

只被 api 使用，因此 argon2-cffi / PyJWT 这类凭据依赖可以安全地留在 api 镜像里。
被 vector 也要用的配置读写（嵌入端点、系统设置）在 common/services。
"""