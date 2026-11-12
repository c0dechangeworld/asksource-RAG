#!/usr/bin/env bash
# AskSourceRAG 全局一键启动：同时拉起后端(FastAPI:8000)与前端(Vite:5173)
# 用法:
#   ./run.sh            启动两端，Ctrl+C 一并退出
#   ./run.sh backend    只启动后端
#   ./run.sh frontend   只启动前端
set -uo pipefail

cd "$(dirname "$0")"

# 开启 job control：每个后台任务独立进程组，清理时可整组杀掉（含 uvicorn/vite 子进程）
set -m

PIDS=()

cleanup() {
    trap - EXIT INT TERM
    echo
    echo "→ 正在停止所有服务 ..."
    for pid in "${PIDS[@]}"; do
        kill -- "-$pid" 2>/dev/null
    done
    wait 2>/dev/null
    echo "✓ 已全部停止"
}
trap cleanup EXIT INT TERM

start() {  # start <名称> <脚本>
    local name=$1 script=$2
    if [[ ! -x "$script" ]]; then
        echo "✗ 缺少可执行脚本 $script（先 chmod +x）"
        exit 1
    fi
    "./$script" &
    PIDS+=($!)
    echo "✓ $name 已启动 (pgid $!)"
}

TARGET="${1:-all}"
case "$TARGET" in
    backend)          start "后端 FastAPI" backend/run.sh ;;
    frontend)         start "前端 Vite"   frontend/run.sh ;;
    all)              start "后端 FastAPI" backend/run.sh
                      start "前端 Vite"   frontend/run.sh ;;
    *)                echo "用法: $0 [backend|frontend|all]"; exit 1 ;;
esac

echo ""
echo "──────────────────────────────────────────"
echo "  前端  http://localhost:5173"
echo "  后端  http://127.0.0.1:8000/docs"
echo "  联调  前端内 /api/<服务>/* 经 Vite 代理按服务分流（见 vite.config.ts）"
echo "──────────────────────────────────────────"
echo "按 Ctrl+C 停止全部服务"

# 任一服务退出即整体收尾（bash 3.2 无 wait -n，轮询各进程组存活状态）
while true; do
    for pid in "${PIDS[@]}"; do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "✗ 有服务已退出 (pid $pid)，整体停止"
            exit 1
        fi
    done
    sleep 2
done
