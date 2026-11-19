# AskSourceRAG api 服务镜像（8000）：FastAPI + uvicorn（生产，无 --reload）
# 构建上下文是 backend/ 根（compose 里 context: ./backend），COPY 走显式白名单：
# 只装本服务的依赖、只拷本服务的代码 + 共享层 common/。装漏依赖在 import 期就炸，
# 比任何"注释里约定谁不装什么"都响。
FROM python:3.13-slim

# cryptography / argon2-cffi 均有 manylinux 二进制轮子，无需装编译工具链
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先装依赖，利用层缓存：requirements.txt 不变时不重复构建
COPY api_service/requirements.txt ./api_service/
RUN pip install -r api_service/requirements.txt

# 应用代码：共享层 + 本服务（其余两个服务目录与 tests/ 不进本镜像，见白名单）
COPY common/ ./common/
COPY api_service/ ./api_service/
COPY alembic/ ./alembic/
COPY alembic.ini ./

COPY docker-entrypoint.sh ./

RUN chmod +x ./docker-entrypoint.sh

# 非 root 运行更安全；keys 目录由 compose 以只读卷挂载进来并授权给该用户
RUN useradd -m -u 10001 appuser && chown -R appuser:appuser /app
USER appuser

# 角色固化在镜像里：SERVICE_ROLE 决定 entrypoint 起哪个 ASGI 对象、要不要跑迁移，
# 不再由 compose 注入（注入错就是"chunk 容器跑 api 代码"这类静默错配）。
ENV SERVICE_ROLE=api
EXPOSE 8000

# 入口脚本负责：等 DB 就绪 → alembic upgrade head（仅 api，镜像里没有 alembic 的角色自动跳过）→ 起 uvicorn
ENTRYPOINT ["./docker-entrypoint.sh"]
