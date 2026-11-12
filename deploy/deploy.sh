#!/usr/bin/env bash
# AskSourceRAG 服务器端部署脚本（由 Jenkins 经 SSH 调用，也可手动执行）
# 用法:
#   ./deploy/deploy.sh [REF]
#     REF: 分支名(如 main) / 标签 / commit SHA。默认 main。
#          传入 commit SHA 即可实现"回滚到指定版本"。
#
# 职责: fetch → 切到 REF → docker compose build → up -d → 本地健康校验；失败自动回滚上一版本。
set -euo pipefail

REF="${1:-main}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1/health}"
MARKER=".deployed_sha"          # 记录当前已部署 commit，供审计与回滚参照

# 切到仓库根（脚本在 deploy/ 下）
cd "$(dirname "$0")/.."
ROOT="$(pwd)"

log() { echo "[deploy $(date '+%F %T')] $*"; }

# ---------- 1. 记录部署前状态（用于失败回滚）----------
PREV_SHA="$(cat "$MARKER" 2>/dev/null || git rev-parse HEAD)"
log "当前已部署: ${PREV_SHA}  |  目标 REF: ${REF}"

# ---------- 2. 拉取并切换版本 ----------
git fetch --all --tags --prune

if git show-ref --verify --quiet "refs/remotes/origin/${REF}"; then
    # REF 是远端分支：快进式检出并强制对齐远端
    log "REF '${REF}' 识别为远端分支，checkout + reset 到 origin/${REF}"
    git checkout "${REF}"
    git reset --hard "origin/${REF}"
else
    # REF 是 tag 或 commit SHA：游离检出
    log "REF '${REF}' 识别为 tag/commit，执行游离检出"
    git checkout -f "${REF}"
fi

NEW_SHA="$(git rev-parse HEAD)"
log "已切到: ${NEW_SHA} ($(git log -1 --pretty=%s))"

# ---------- 3. 构建 + 启动（compose 入口会自动跑 alembic 迁移）----------
log "docker compose build ..."
docker compose build

log "docker compose up -d ..."
docker compose up -d

# ---------- 4. 健康校验 ----------
health_ok() {
    for i in $(seq 1 12); do
        code="$(curl -s -o /dev/null -w '%{http_code}' "$HEALTH_URL" || echo 000)"
        if [ "$code" = "200" ]; then return 0; fi
        log "等待服务就绪 ($i/12, code=$code) ..."; sleep 5
    done
    return 1
}

if health_ok; then
    echo "$NEW_SHA" > "$MARKER"
    log "✓ 部署成功: ${NEW_SHA}"
    docker compose ps
    exit 0
fi

# ---------- 5. 失败自动回滚到上一版本 ----------
log "✗ 健康校验失败，回滚到 ${PREV_SHA} ..."
git checkout -f "$PREV_SHA"
docker compose build
docker compose up -d
log "已回滚完成，服务指向: $(git rev-parse HEAD)"
docker compose ps
exit 1   # 仍返回非 0 让 Jenkins 标红
