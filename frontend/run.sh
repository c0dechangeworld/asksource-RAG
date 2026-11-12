#!/usr/bin/env bash
# AskSourceRAG 前端一键启动脚本
# 用法:
#   ./run.sh              开发模式（HMR，端口 5173）
#   ./run.sh 3000         指定端口
#   HOST=0.0.0.0 ./run.sh 局域网可访问（手机联调）
set -euo pipefail

# 切到脚本所在目录，保证 pnpm 找到本项目的 package.json / lockfile
cd "$(dirname "$0")"

PORT="${1:-${PORT:-5173}}"
HOST="${HOST:-}"

# ---------- 环境检查 ----------
if ! command -v node >/dev/null 2>&1; then
    echo "✗ 未找到 node，请先安装（本项目使用 nvm 管理的 Node 26）"
    exit 1
fi

if ! command -v pnpm >/dev/null 2>&1; then
    echo "✗ 未找到 pnpm（项目使用 pnpm-lock.yaml 管理依赖），请执行:"
    echo "  corepack enable  或  npm i -g pnpm"
    exit 1
fi

# ---------- 依赖安装（node_modules 缺失或 lockfile 更新时）----------
if [[ ! -d "node_modules" ]] || [[ "pnpm-lock.yaml" -nt "node_modules" ]]; then
    echo "→ 安装/更新依赖 pnpm install ..."
    pnpm install --frozen-lockfile
fi

# ---------- 启动 ----------
ARGS=(--port "$PORT")
[[ -n "$HOST" ]] && ARGS+=(--host "$HOST")

echo "→ 启动 Vite 开发服务器: http://localhost:${PORT}  (Ctrl+C 退出)"
# 注意不能写成 pnpm dev -- --port：vite 会把 -- 视为选项解析终止符导致 --port 失效
exec pnpm dev "${ARGS[@]}"
