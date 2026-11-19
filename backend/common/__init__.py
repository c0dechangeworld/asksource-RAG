"""共享层：三个镜像都 COPY 的唯一一份基础设施、数据模型与跨服务契约。

这里放的是"三个服务都必须同意同一份"的东西：配置、数据库会话、模型与仓储、外部能力适配
（文件存储、服务间 HTTP 客户端、内部鉴权、密钥加解密）、被两个以上服务共用的用例编排，
以及摄取契约（core/ingest_contract）。判据只有一个：只要它把某个服务专属的重依赖带进
另外两个进程的 import 链，它就不该在这里。

刻意不做聚合 import：__init__ 里每一条顶层 import 都会被三个镜像同时背上，拆镜像后那就是
依赖泄漏本身（曾经的 services/__init__ 拉 auth_service、schemas/__init__ 拉 EmailStr 就是
两条现成的泄漏边）。除 models 外一律空聚合——alembic 靠 models/__init__ 注册 metadata。
"""