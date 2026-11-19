#!/usr/bin/env bash
# 后端容器入口：等数据库就绪 →（仅 api 角色）执行迁移 → 启动 uvicorn
#
# 三个镜像、三种角色（SERVICE_ROLE 由各自 Dockerfile 固化）：目录已按服务分开，
# 依赖子集由三份 requirements 强制，本脚本只剩"按角色起哪个 ASGI 对象、要不要跑迁移"。
# 每个镜像里只有它自己那个服务包 + common/，另两个包的 import 会直接 ModuleNotFoundError。
set -euo pipefail

cd /app

ROLE="${SERVICE_ROLE:-api}"
case "$ROLE" in
    api)
        APP_MODULE="api_service.main:app"
        DEFAULT_PORT=8000
        ;;
    chunk)
        APP_MODULE="chunk_service.main:app"
        DEFAULT_PORT=8001
        ;;
    vector)
        APP_MODULE="vector_service.main:app"
        DEFAULT_PORT=8002
        ;;
    *)
        echo "✗ 未知 SERVICE_ROLE=$ROLE（可选：api | chunk | vector）" >&2
        exit 1
        ;;
esac

# JWT 私钥缺失只告警不退出（与 run.sh 一致的思路：私钥由挂载卷提供）。
# 只查 api 角色：两个内部服务走共享密钥，不签也不验用户令牌，本来就不该挂 keys/。
if [[ "$ROLE" == "api" && ! -f "keys/jwt_private.pem" ]]; then
    echo "⚠ 未找到 keys/jwt_private.pem，令牌签发将不可用；请在宿主机生成密钥对后重新挂载" >&2
fi

# ---------- 等待数据库可连（compose 已用 healthcheck 兜底，这里再重试一次更稳）----------
echo "→ 等待数据库连接 ..."
for i in $(seq 1 30); do
    if python -c "
import asyncio, os
from sqlalchemy.ext.asyncio import create_async_engine
async def main():
    e = create_async_engine(os.environ['DATABASE_URL'], pool_pre_ping=True)
    async with e.connect() as c:
        await c.execute(__import__('sqlalchemy').text('SELECT 1'))
    await e.dispose()
asyncio.run(main())
" 2>/dev/null; then
        echo "✓ 数据库已就绪"
        break
    fi
    if [[ "$i" -eq 30 ]]; then
        echo "✗ 等待数据库超时（30 次）" >&2
        exit 1
    fi
    sleep 2
done

# ---------- 数据库迁移（只由 api 角色跑一次）----------
# alembic 没有跨进程锁，三容器同时 upgrade head 会互踩 alembic_version 表，故表结构只归 api。
# alembic.ini 只 COPY 进 api 镜像，故再叠一层文件存在性判断：角色配错也只会跳过而不是崩。
# 内部服务仍可能抢在 backend 迁移完成前起来（healthcheck 只保证 MySQL 通、不保证 schema 新）：
# 代价是那一轮作业读表失败转 failed，用户重摄即可，不会写坏数据。
if [[ "$ROLE" == "api" && -f "alembic.ini" ]]; then
    echo "→ 执行 alembic upgrade head ..."
    alembic upgrade head
else
    echo "→ 角色 $ROLE 不执行迁移（表结构归 api 镜像）"
fi

# ---------- 启动 ----------
# worker 数：内部服务默认 1——chunk 的内存闸门信号量是进程级的，开 n 个 worker 等于把
# 峰值内存乘 n；vector 纯等 HTTP，单进程足够，多开只会多抢 embedding 并发把上游打限流。
WORKERS="${UVICORN_WORKERS:-$([ "$ROLE" = "api" ] && echo 2 || echo 1)}"
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-$DEFAULT_PORT}"
echo "→ 启动 uvicorn: role=${ROLE}, workers=${WORKERS}, ${HOST}:${PORT}"
# --proxy-headers + --forwarded-allow-ips：信任前置 Nginx 透传的 X-Forwarded-*，正确识别真实协议/IP
exec uvicorn "$APP_MODULE" \
    --host "$HOST" --port "$PORT" \
    --workers "$WORKERS" \
    --proxy-headers --forwarded-allow-ips "*"
