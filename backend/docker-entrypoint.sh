#!/usr/bin/env bash
# 后端容器入口：等数据库就绪 → 执行迁移 → 启动 uvicorn（生产多 worker）
set -euo pipefail

cd /app

# JWT 私钥缺失只告警不退出（与 run.sh 一致的思路：私钥由挂载卷提供）
if [[ ! -f "keys/jwt_private.pem" ]]; then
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

# ---------- 数据库迁移（单容器内执行一次，幂等）----------
echo "→ 执行 alembic upgrade head ..."
alembic upgrade head

# ---------- 启动 ----------
WORKERS="${UVICORN_WORKERS:-2}"
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8000}"
echo "→ 启动 uvicorn: workers=${WORKERS}, ${HOST}:${PORT}"
# --proxy-headers + --forwarded-allow-ips：信任前置 Nginx 透传的 X-Forwarded-*，正确识别真实协议/IP
exec uvicorn app.main:app \
    --host "$HOST" --port "$PORT" \
    --workers "$WORKERS" \
    --proxy-headers --forwarded-allow-ips "*"
