#!/usr/bin/env bash
# AskSourceRAG 后端一键启动脚本（一个仓库、三个服务包，与三份 Dockerfile/入口的 SERVICE_ROLE 一致）
# 用法:
#   ./run.sh                  开发模式起 api（热重载，端口 8000）
#   ./run.sh 8001 chunk       起 chunk 服务（解析切分）
#   ./run.sh 8002 vector      起 vector 服务（向量化入库）
#   PORT=8080 ./run.sh        同上（环境变量优先）
# 日常不用手敲三条：项目根的 ./run.sh 会一次把 api + chunk + vector 全拉起。
set -euo pipefail

# 切到脚本所在目录，保证相对路径（.env、keys）与 alembic 稳定
cd "$(dirname "$0")"

VENV=".venv"
ROLE="${2:-${SERVICE_ROLE:-api}}"
PORT="${1:-${PORT:-}}"

# 角色 → 服务包里的 ASGI 对象 + 默认端口。两个内部服务不签也不验用户令牌，因此不需要 keys/，
# 也不跑 alembic：三进程同时 upgrade head 会互踩 alembic_version（alembic 无跨进程锁）。
case "$ROLE" in
    api)    APP_MODULE="api_service.main:app";      PORT="${PORT:-8000}" ;;
    chunk)  APP_MODULE="chunk_service.main:app";    PORT="${PORT:-8001}" ;;
    vector) APP_MODULE="vector_service.main:app";   PORT="${PORT:-8002}" ;;
    *)
        echo "✗ 未知角色 $ROLE（可选：api | chunk | vector）" >&2
        exit 1
        ;;
esac
HOST="${HOST:-127.0.0.1}"
# 下游地址默认指向哪：与下面启动的三个进程保持同源
CHUNK_PORT="${CHUNK_PORT:-8001}"
VECTOR_PORT="${VECTOR_PORT:-8002}"

# ---------- 环境检查 ----------
if [[ ! -x "$VENV/bin/uvicorn" ]]; then
    echo "✗ 未找到虚拟环境 $VENV/，请先执行:"
    echo "  python3 -m venv $VENV && $VENV/bin/pip install -r requirements-dev.txt"
    exit 1
fi

[[ -f ".env" ]] || echo "⚠ 缺少 .env，将使用配置默认值（数据库连接可能失败）"

if [[ "$ROLE" == "api" && ! -f "keys/jwt_private.pem" ]]; then
    echo "✗ 缺少 JWT 私钥 keys/jwt_private.pem，令牌签发不可用，请先密钥初始化"
    exit 1
fi

# ---------- 本地摄取链路补齐 ----------
# 三服务靠 HTTP 串起来，地址没配就等于“下游不存在”：api 会当场 503，chunk 会把文档停在
# chunked。本地一键起三进程时这些地址总是回环，所以 .env 里没写就在此补默认值（写了不覆盖）。
if [[ "$ROLE" == "api" ]]; then
    grep -qsE '^[[:space:]]*CHUNK_SERVICE_URL=' .env \
        || export CHUNK_SERVICE_URL="http://127.0.0.1:${CHUNK_PORT}"
    grep -qsE '^[[:space:]]*VECTOR_SERVICE_URL=' .env \
        || export VECTOR_SERVICE_URL="http://127.0.0.1:${VECTOR_PORT}"
elif [[ "$ROLE" == "chunk" ]]; then
    grep -qsE '^[[:space:]]*VECTOR_SERVICE_URL=' .env \
        || export VECTOR_SERVICE_URL="http://127.0.0.1:${VECTOR_PORT}"
fi

# ---------- 数据库迁移（只由 api 角色执行，幂等可重复）----------
if [[ "$ROLE" == "api" ]]; then
    echo "→ 执行 alembic 迁移 ..."
    "$VENV/bin/alembic" upgrade head
else
    echo "→ 角色 $ROLE 不执行迁移（表结构归 api）"
fi

# ---------- 启动 ----------
echo "→ 启动 ${ROLE} 服务: http://$HOST:$PORT  (docs: /docs, Ctrl+C 退出)"
exec "$VENV/bin/uvicorn" "$APP_MODULE" \
    --host "$HOST" --port "$PORT" \
    --reload
