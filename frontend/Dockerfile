# AskSourceRAG 前端镜像：pnpm 构建静态产物 → Nginx 托管并反代 /api
# 注意：本 Dockerfile 的构建上下文是「仓库根目录」（见 docker-compose.yml 的 context: .），
# 因此下面所有 COPY 源路径都带 frontend/ 或 deploy/ 前缀。

# ---------- 构建阶段 ----------
FROM node:26-alpine AS build
WORKDIR /app

# lockfileVersion 9.0 → 固定 pnpm 9，避免版本漂移导致 --frozen-lockfile 失败
RUN corepack enable && corepack prepare pnpm@9.15.0 --activate

# 先装依赖（缓存层）
COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile

# 再拷源码并构建
COPY frontend/ ./
RUN pnpm build          # 产物在 /app/dist

# ---------- 运行阶段 ----------
FROM nginx:1.27-alpine AS runtime

# 反向代理 + SPA 配置（含 /api/ → backend:8000）
COPY deploy/nginx.conf /etc/nginx/conf.d/default.conf

# 静态产物
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80

HEALTHCHECK --interval=30s --timeout=3s --retries=3 \
    CMD wget -qO- http://localhost/ >/dev/null 2>&1 || exit 1
