"""共享的业务编排：被两个以上服务使用的配置读写（超管登记的端点配置、系统设置）。

只被 api 使用的用例（认证、知识库 CRUD、LLM/rerank 配置）在 api_service/services。
本子包不做聚合 import（见 common/__init__ 的判据）。
"""