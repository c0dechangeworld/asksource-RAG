#!/usr/bin/env bash
# AskSourceRAG 后端一键启动脚本
# 用法:
#   ./run.sh              开发模式（热重载，端口 8000）
#   ./run.sh 8080         指定端口
#   PORT=8080 ./run.sh    同上（环境变量优先）
set -euo pipefail

# 切到脚本所在目录，保证相对路径（.env、keys）与 alembic 稳定
cd "$(dirname "$0")"

VENV=".venv"
PORT="${1:-${PORT:-8000}}"
HOST="${HOST:-127.0.0.1}"

# ---------- 环境检查 ----------
if [[ ! -x "$VENV/bin/uvicorn" ]]; then
    echo "✗ 未找到虚拟环境 $VENV/，请先执行:"
    echo "  python3 -m venv $VENV && $VENV/bin/pip install -r requirements.txt"
    exit 1
fi

[[ -f ".env" ]] || echo "⚠ 缺少 .env，将使用配置默认值（数据库连接可能失败）"

if [[ ! -f "keys/jwt_private.pem" ]]; then
    echo "✗ 缺少 JWT 私钥 keys/jwt_private.pem，令牌签发不可用，请先密钥初始化"
    exit 1
fi

# ---------- 数据库迁移（幂等，安全可重复执行）----------
echo "→ 执行 alembic 迁移 ..."
"$VENV/bin/alembic" upgrade head

# ---------- 启动 ----------
echo "→ 启动 FastAPI: http://$HOST:$PORT  (docs: /docs, Ctrl+C 退出)"
exec "$VENV/bin/uvicorn" app.main:app \
    --host "$HOST" --port "$PORT" \
    --reload
