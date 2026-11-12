# AskSourceRAG 后端镜像：FastAPI + uvicorn（生产，无 --reload）
FROM python:3.13-slim

# cryptography / argon2-cffi 均有 manylinux 二进制轮子，无需装编译工具链
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先装依赖，利用层缓存：requirements.txt 不变时不重复构建
COPY requirements.txt ./
RUN pip install -r requirements.txt

# 拷贝应用代码（.dockerignore 已排除 .venv/keys/.env 等）
COPY . .

RUN chmod +x ./docker-entrypoint.sh

# 非 root 运行更安全；keys 目录由 compose 以只读卷挂载进来并授权给该用户
RUN useradd -m -u 10001 appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# 入口脚本负责：等 DB 就绪 → alembic upgrade head → 启动多 worker uvicorn
ENTRYPOINT ["./docker-entrypoint.sh"]
