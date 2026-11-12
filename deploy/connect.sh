#!/usr/bin/env bash
# AskSourceRAG 云服务器快速连接脚本（在 PyCharm 终端里用）
#
# 首次使用:
#   cp deploy/connect.env.example deploy/connect.env
#   vim deploy/connect.env        # 填服务器 IP / 用户 / 私钥路径（该文件已 gitignore，不入库）
#
# 用法:
#   ./deploy/connect.sh                 # 直接 SSH 登录服务器
#   ./deploy/connect.sh status          # docker compose ps + 健康检查
#   ./deploy/connect.sh logs [服务]     # 跟踪日志，服务可为 backend/frontend/db，缺省全部
#   ./deploy/connect.sh up [服务]       # docker compose up -d [服务]
#   ./deploy/connect.sh restart [服务]  # 重启容器
#   ./deploy/connect.sh build [服务]    # 重建镜像
#   ./deploy/connect.sh sh <服务>       # 进入容器内部 shell（backend/frontend/db）
#   ./deploy/connect.sh mysql           # 进 MySQL 命令行
#   ./deploy/connect.sh deploy [REF]    # 执行服务器端 deploy.sh 发版（默认 main）
#   ./deploy/connect.sh -- <命令>       # 在服务器上执行任意命令，如: ./deploy/connect.sh -- df -h
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="$SCRIPT_DIR/connect.env"

# ---------- 读取配置（环境变量可覆盖 connect.env） ----------
[ -f "$ENV_FILE" ] && source "$ENV_FILE"

ASR_SSH_HOST="${ASR_SSH_HOST:-}"
ASR_SSH_USER="${ASR_SSH_USER:-deploy}"
ASR_SSH_PORT="${ASR_SSH_PORT:-22}"
ASR_SSH_KEY="${ASR_SSH_KEY:-}"
ASR_APP_DIR="${ASR_APP_DIR:-/opt/asksourcerag}"

if [ -z "$ASR_SSH_HOST" ]; then
    echo "✗ 未配置服务器地址。请执行:" >&2
    echo "    cp $ENV_FILE.example $ENV_FILE && vim $ENV_FILE" >&2
    exit 1
fi

# ---------- 组装 ssh 参数 ----------
SSH_ARGS=(-o ServerAliveInterval=30 -o ServerAliveCountMax=3 -p "$ASR_SSH_PORT")
[ -n "$ASR_SSH_KEY" ] && SSH_ARGS+=(-i "$ASR_SSH_KEY")
TARGET="${ASR_SSH_USER}@${ASR_SSH_HOST}"

# 在远端执行命令（自动 cd 到应用目录）
remote() {
    ssh "${SSH_ARGS[@]}" "$TARGET" "cd '$ASR_APP_DIR' && $*"
}

# 同上，但分配伪终端（交互式命令必须用它：进容器 shell、MySQL 命令行）
remote_t() {
    ssh -t "${SSH_ARGS[@]}" "$TARGET" "cd '$ASR_APP_DIR' && $*"
}

# compose 快捷封装
compose_logs()    { remote "docker compose logs -f --tail=100 ${1:-}"; }
compose_up()      { remote "docker compose up -d ${1:-}"; }
compose_restart() { remote "docker compose restart ${1:-}"; }
compose_build()   { remote "docker compose build ${1:-} && docker compose up -d ${1:-}"; }
compose_exec()    { remote_t "docker compose exec ${1:?用法: sh <backend|frontend|db>} bash"; }

case "${1:-ssh}" in
    ssh)
        # 交互式登录；退出即结束
        exec ssh "${SSH_ARGS[@]}" -t "$TARGET" "cd '$ASR_APP_DIR' 2>/dev/null; exec \$SHELL -l"
        ;;
    status)
        remote 'echo "== compose ps =="; docker compose ps; echo; echo "== health =="; curl -s http://127.0.0.1/health; echo'
        ;;
    logs)
        compose_logs "${2:-}"
        ;;
    up)
        compose_up "${2:-}"
        ;;
    restart)
        compose_restart "${2:-}"
        ;;
    build)
        compose_build "${2:-}"
        ;;
    sh)
        compose_exec "${2:-}"
        ;;
    mysql)
        # 用 db 容器内置环境变量登录，密码不落本地配置
        remote_t 'docker compose exec db sh -c '\''exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE"'\'''
        ;;
    deploy)
        remote "./deploy/deploy.sh ${2:-main}"
        ;;
    --)
        shift
        remote "$*"
        ;;
    *)
        echo "未知子命令: $1" >&2
        sed -n '4,20p' "$0"
        exit 1
        ;;
esac
