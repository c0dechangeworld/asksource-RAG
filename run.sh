#!/usr/bin/env bash
# AskSourceRAG 全局一键启动：拉起后端三个服务(api/chunk/vector)与前端(Vite)
# 后端拆三进程是有意为之的：解析 OOM 只能带走 chunk-svc，接口与已落库切片不受牵连（详见
# backend/common/core/ingest_contract 与 backend/chunk_service/processor 的模块注释）。只想跑一个进程的写法已不再支持。
# 用法:
#   ./run.sh            启动全部，Ctrl+C 一并退出
#   ./run.sh backend    只启动后端三个服务
#   ./run.sh frontend   只启动前端
#   ./run.sh chunk      只启动解析切分服务
#   ./run.sh vector     只启动向量化入库服务
# 端口可覆盖: BACKEND_PORT=8080 CHUNK_PORT=8101 VECTOR_PORT=8102 FRONTEND_PORT=3000 ./run.sh
set -uo pipefail

cd "$(dirname "$0")"

# 开启 job control：每个后台任务独立进程组，清理时可整组杀掉（含 uvicorn/vite 子进程）
set -m

# ---------- 单一数据源：端口 ----------
BACKEND_PORT="${BACKEND_PORT:-8000}"
CHUNK_PORT="${CHUNK_PORT:-8001}"
VECTOR_PORT="${VECTOR_PORT:-8002}"
FRONTEND_PORT="${FRONTEND_PORT:-5173}"
# 传给 backend/run.sh：它据此补齐“下游地址”（子进程靠环境变量读回）
export CHUNK_PORT VECTOR_PORT

PIDS=()

# ---------- 端口回收 ----------
# 场景：上次 run.sh 被强杀(关终端/SIGKILL)，trap 未执行，uvicorn --reload 的
# master+worker 变孤儿继续占端口，导致本次 "Address already in use"。
# 这里只杀"监听目标端口的进程"，精确到 pid，不按进程组乱杀，避免误伤无关程序。
free_port() {  # free_port <端口>
    local port=$1 pids
    pids=$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null | tr '\n' ' ')
    [[ -z "${pids// }" ]] && return 0

    echo "⚠ 端口 $port 已被占用 (pid:$pids)，正在回收 ..."
    kill $pids 2>/dev/null                      # SIGTERM 优雅退出(不带引号，靠词分割传多个 pid)
    for _ in 1 2 3 4 5; do                      # 最多等 5s 让端口释放
        sleep 1
        pids=$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null | tr '\n' ' ')
        [[ -z "${pids// }" ]] && { echo "✓ 端口 $port 已释放"; return 0; }
    done

    echo "→ 优雅退出超时，强制 SIGKILL (pid:$pids)"
    kill -9 $pids 2>/dev/null
    sleep 1
    if [[ -n "$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null | tr -d ' \n')" ]]; then
        echo "✗ 无法释放端口 $port，请手动排查：lsof -iTCP:$port -sTCP:LISTEN"
        exit 1
    fi
    echo "✓ 端口 $port 已释放"
}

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

start() {  # start <名称> <脚本> [传给脚本的参数...]
    local name=$1 script=$2
    shift 2
    if [[ ! -x "$script" ]]; then
        echo "✗ 缺少可执行脚本 $script（先 chmod +x）"
        exit 1
    fi
    "$script" "$@" &
    PIDS+=($!)
    echo "✓ $name 已启动 (pgid $!)"
}

TARGET="${1:-all}"

start_api() {
    free_port "$BACKEND_PORT"
    start "后端 api    " backend/run.sh "$BACKEND_PORT" api
}
start_chunk() {
    free_port "$CHUNK_PORT"
    start "chunk 解析切分" backend/run.sh "$CHUNK_PORT" chunk
}
start_vector() {
    free_port "$VECTOR_PORT"
    start "vector 向量化 " backend/run.sh "$VECTOR_PORT" vector
}
start_frontend() {
    free_port "$FRONTEND_PORT"
    start "前端 Vite"   frontend/run.sh "$FRONTEND_PORT"
}

case "$TARGET" in
    backend)
        start_api; start_chunk; start_vector ;;
    chunk)
        start_chunk ;;
    vector)
        start_vector ;;
    frontend)
        start_frontend ;;
    all)
        start_api; start_chunk; start_vector; start_frontend ;;
    *)
        echo "用法: $0 [backend|chunk|vector|frontend|all]"; exit 1 ;;
esac

echo ""
echo "──────────────────────────────────────────"
echo "  前端      http://localhost:${FRONTEND_PORT}"
echo "  api       http://127.0.0.1:${BACKEND_PORT}/docs   对话 + CRUD（不跑摄取）"
echo "  chunk     http://127.0.0.1:${CHUNK_PORT}/docs     解析切分（只接受内部调用）"
echo "  vector    http://127.0.0.1:${VECTOR_PORT}/docs    向量化入库 + Milvus 唯一出口"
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
