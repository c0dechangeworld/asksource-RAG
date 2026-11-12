# AskSourceRAG 云服务器部署手册（2C4G 单机 · Docker Compose · 自建 MySQL）

本手册对应仓库里已生成的这套编排文件：

| 文件 | 作用 |
|---|---|
| `docker-compose.yml` | 编排 db / backend / frontend 三个服务 |
| `.env.example` | 环境变量模板（数据库密码、密钥、worker 数等） |
| `backend/Dockerfile` + `backend/docker-entrypoint.sh` | 后端镜像；启动前自动跑 `alembic upgrade head` |
| `frontend/Dockerfile` | 前端多阶段：`pnpm build` 产物 → Nginx 镜像 |
| `deploy/nginx.conf` | Nginx：SPA 静态托管 + `/api/` 反代后端（前后端同域） |
| `deploy/backup.sh` | 每日 `mysqldump` 备份脚本 |

架构一览：

```
用户 ──80/443──▶ frontend(Nginx)  ──/api/──▶  backend(uvicorn x2) ──▶  db(MySQL 8)
                  └─ 静态 dist                    └─ 只读挂载 keys/       └─ 卷 mysql_data（不对公网）
```

---

## 0. 前置说明与成本

- 省钱方案：数据库跑在本机 MySQL 容器。**代价**是没有云 RDS 的自动备份/高可用，必须靠 `deploy/backup.sh` + 异地同步兜底（见第 6 节）。
- 数据量/用户量起来后，可平滑迁移到云 RDS：导出 → 导入 RDS → 改 `.env` 的 `DATABASE_URL` 指向 RDS → `docker compose up -d backend`（去掉 db 服务）。
- 本手册假设服务器为 **Linux（Ubuntu 22.04 / Debian 12 / CentOS Stream）**，已具备 root 或 sudo 权限。

---

## 1. 装 Docker（服务器上，只需一次）

```bash
# Ubuntu/Debian 官方脚本最省事
curl -fsSL https://get.docker.com | sh
systemctl enable --now docker

# 验证 docker + compose 插件
docker --version
docker compose version        # 注意是 "docker compose"，不是老的 docker-compose
```

建议以普通用户跑 docker，避免每次 sudo：

```bash
sudo usermod -aG docker $USER && newgrp docker
```

---

## 2. 拉取代码

```bash
git clone <你的仓库地址> /opt/asksourcerag
cd /opt/asksourcerag
```

> 私钥 `backend/keys/` 与 `.env` 都被 `.gitignore` 排除，不会随仓库带来，需在下两步手动生成。

---

## 3. 生成 JWT 密钥对（RS256）

后端 [security.py](../backend/app/core/security.py) 用私钥签发、公钥验签，密钥从 `backend/keys/` 读取，且 compose 以**只读卷**挂载，不进镜像。

```bash
mkdir -p backend/keys
openssl genrsa -out backend/keys/jwt_private.pem 2048
openssl rsa  -in backend/keys/jwt_private.pem -pubout -out backend/keys/jwt_public.pem
chmod 600 backend/keys/jwt_private.pem
chmod 644 backend/keys/jwt_public.pem
```

---

## 4. 配置环境变量 `.env`

```bash
cp .env.example .env
vim .env
chmod 600 .env
```

**必须改的项**（其余可用默认）：

| 变量 | 说明 | 生成方式 |
|---|---|---|
| `DB_ROOT_PASSWORD` | MySQL root 密码 | 强随机串 |
| `DB_USER` / `DB_PASSWORD` | 业务库账号/密码 | 强随机串 |
| `DB_NAME` | 库名 | 默认 `asksource` 即可 |
| `SECRET_KEY` | 非 JWT 随机密钥 | `python3 -c "import secrets;print(secrets.token_urlsafe(48))"` |

`DATABASE_URL` **不用手写**——compose 会用 `DB_USER/DB_PASSWORD/DB_NAME` 自动拼成指向 `db` 服务、走容器内网的地址。

---

## 5. 构建并启动

```bash
cd /opt/asksourcerag
docker compose build           # 首次会拉基础镜像 + 装依赖 + 前端 pnpm build，较慢
docker compose up -d           # 后台启动；db 健康后 backend 自动跑 alembic 迁移
```

查看状态与日志：

```bash
docker compose ps
docker compose logs -f backend     # 应看到「数据库已就绪 → alembic upgrade head → 启动 uvicorn」
docker compose logs -f db
```

**验证**：

```bash
curl -i http://127.0.0.1/health            # 期望 {"status":"ok",...}
curl -i http://127.0.0.1/api/auth/v1/...   # 走 Nginx 反代到后端
```

浏览器访问服务器公网 IP，应看到前端登录页；注册/登录能拿到 token 即打通。

---

## 6. 数据库备份（自建 DB 的重中之重）

### 6.1 手动备份一次

```bash
./deploy/backup.sh
# 产物：backup/asksource_YYYYmmdd_HHMMSS.sql.gz
```

### 6.2 配 cron 每天 3:00 自动备份

```bash
crontab -e
# 追加（按实际路径替换 /opt/asksourcerag）
0 3 * * * cd /opt/asksourcerag && ./deploy/backup.sh >> backup/backup.log 2>&1
```

### 6.3 备份必须离开本机 ⚠️

本机备份只防误删，**不防磁盘/整机损坏**。务必再同步到对象存储（阿里云 OSS / 腾讯云 COS，几块钱/月）或另一台机器：

```bash
# 示例：ossutil 同步
ossutil cp -r /opt/asksourcerag/backup/ oss://your-bucket/asr-backup/
# 或 rsync 到另一台主机
rsync -az /opt/asksourcerag/backup/ user@other-host:/path/asr-backup/
```

### 6.4 恢复（演练过才算有效）

```bash
gunzip -c backup/asksource_XXXX.sql.gz | \
  docker compose exec -T db sh -c 'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE"'
```

---

## 7. 域名与 HTTPS（上线建议）

当前 compose 只开 80。绑域名 + HTTPS 两种做法：

**A. 云厂商免费证书 + SLB/CDN 卸载**：在阿里云/腾讯云申请证书配到负载均衡，回源到服务器 80。最省事，容器内不用管证书。

**B. 服务器自签（Let's Encrypt）**：
1. 域名 A 记录解析到服务器 IP；
2. 临时停前端或直接用 certbot webroot 验证：
   ```bash
   sudo apt install -y certbot
   sudo certbot certonly --webroot -w /opt/asksourcerag/deploy/certwebroot -d your.domain
   ```
3. 参照 [nginx.conf](./nginx.conf) 末尾注释的 443 server 块补上证书路径，把 80 改为 301 跳 https，并在 `docker-compose.yml` 的 frontend 放开 `443:443` 端口与证书目录挂载，然后 `docker compose up -d frontend`。
4. 启用 https 后，若发现后端把请求误判成 http，确认 uvicorn 已带 `--proxy-headers`（入口脚本已加）且 Nginx 传了 `X-Forwarded-Proto https`（配置已含）。

---

## 8. 安全组 / 防火墙

云控制台安全组 + 系统防火墙**只放行 80、443（和 SSH 22）**：

```bash
# ufw 示例
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
```

- `db` 服务**没有**对宿主机映射 3306（compose 里刻意省略 ports），只在容器内网可达，无需额外防护，但别手贱加 `ports: "3306:3306"`。
- `backend` 的 8000 同理不映射，仅经 Nginx 反代。

---

## 9. 日常运维速查

| 场景 | 命令 |
|---|---|
| 改代码后发版 | `git pull && docker compose build && docker compose up -d` |
| 只重建后端 | `docker compose up -d --build backend` |
| 只重建前端 | `docker compose up -d --build frontend` |
| 看资源占用 | `docker stats`（关注 backend/db 是否逼近 mem_limit） |
| 进后端容器 | `docker compose exec backend bash` |
| 进 MySQL | `docker compose exec db mysql -u"$DB_USER" -p"$DB_PASSWORD" "$DB_NAME"` |
| 手动跑迁移 | `docker compose exec backend alembic upgrade head` |
| 全部停止（**数据保留在卷**） | `docker compose down` |
| 停止并**删除数据卷**（危险，清空数据库） | `docker compose down -v` |
| 磁盘清理悬空镜像 | `docker image prune -f` |

内存提示：4G 机器上 `db≈1G / backend≈1G / frontend≈128M`。若 `docker stats` 显示 backend 常触顶或 OOM，把 `.env` 的 `UVICORN_WORKERS` 降为 1 后重建后端。

---

## 10. 上线检查清单（Checklist）

- [ ] `docker compose ps` 三个服务均 `Up`，db 为 `healthy`
- [ ] `curl http://<IP>/health` 返回 ok
- [ ] 注册 → 登录 → 访问受保护接口 → 令牌自动续期，全流程通过
- [ ] `.env`、`backend/keys/` 权限为 600/644，且未出现在 `git status`
- [ ] 安全组只开 22/80/443，3306/8000 不对公网
- [ ] 备份 cron 已配置，且**已做过一次恢复演练**
- [ ] 备份同步到 OSS/COS 或异地机器
- [ ] （如上线域名）HTTPS 证书与 301 跳转已生效

---

## 11. 向量库（Milvus）演进与预留

**当前状态：只预留、未启用**，起停行为与接入前完全一致。设计取向是「轻量起步 + 一条低摩擦的升级路径」。

### 11.1 为什么这么选

Milvus Standalone 是 etcd + MinIO + milvus 三件套，官方下限就要 **~4G 内存**，而这台 2C4G 已被 `MySQL 1G + backend 1G + nginx 128M + 系统` 占满，硬塞必然 OOM。所以：

- **起步用 `milvus-lite`**：`pymilvus` 自带的进程内文件库，随 backend 进程跑，**不额外起容器、不额外占内存**，只吃磁盘和一个 `.db` 文件。中小数据量（百万级向量以内）够用。
- **升级再切 Milvus Standalone**：数据量/并发起来后，切到真正的 Milvus（需先把机器升到 **8G+**）。

### 11.2 关键：靠统一的 `MILVUS_URI` 契约保证可平滑迁移

后端接入时只认一个连接串，lite 和 server 用的是同一套 `MilvusClient` API，换后端只是换 URI，业务代码不动：

| 阶段 | `MILVUS_URI` | 额外资源 |
|---|---|---|
| 起步 lite | `/app/data/milvuslite/milvus.db` | 仅磁盘（挂 `./data/milvus-lite` 卷） |
| 升级 server | `http://milvus:19530` + `MILVUS_TOKEN` | compose `milvus` profile 三件套 + 8G 内存 |

### 11.3 预留了哪些东西

- `docker-compose.yml`：backend 里注释好的 `MILVUS_URI/MILVUS_TOKEN` 透传与 `./data/milvus-lite` 挂载；文件末尾 `profiles: ["milvus"]` 隔离的 milvus/etcd/minio 模板（默认不启动）。
- `.env.example`：向量库变量段（lite/server 两种取值示例 + minio 口令）。
- `.gitignore`：`data/` 已忽略（lite 库文件、未来 etcd/minio/milvus 数据都落这里，不入库）。

### 11.4 启用步骤

**A. 启用 milvus-lite（起步，机器不用升级）**
1. `backend/requirements.txt` 加 `pymilvus>=2.4`（lite 随 pymilvus 提供）。
2. 宿主机准备可写目录：`mkdir -p data/milvus-lite && chown -R 10001:10000 data/milvus-lite`（对应容器内 appuser）。
3. 取消 compose backend 中 `MILVUS_URI` 与 lite 挂载两行注释；`.env` 设 `MILVUS_URI=/app/data/milvuslite/milvus.db`。
4. `docker compose up -d --build backend`。

**B. 升级到 Milvus Standalone（机器需先升到 8G+）**
1. 取消 compose 末尾 milvus/etcd/minio 三个 service 的注释，锁定具体镜像版本。
2. backend 的 `MILVUS_URI` 改成 `http://milvus:19530`，按需填 `MILVUS_TOKEN`，去掉 lite 挂载。
3. `.env` 设 `MINIO_ROOT_PASSWORD` 等；重排内存预算（例：milvus 3g / minio 1g / etcd 512m / backend 1g / MySQL 1g，需 8G 总内存）。
4. `docker compose --profile milvus up -d`。
5. 把 lite 里的历史向量按 collection 重新导入 server（lite→server 无自动同步，按业务重灌或导出导入）。

> 19530 / etcd / minio 均只在容器内网，不对公网映射，与 MySQL 同样处理。

---

## 附：开发 vs 生产启动的区别（为什么不能直接用 run.sh 上线）

`backend/run.sh`、`frontend/run.sh` 是**开发脚本**：后端带 `--reload`、绑 `127.0.0.1`，前端用 `pnpm dev` 起 Vite dev server（其代理只在开发期生效）。生产改用本套 Docker 编排：后端多 worker 无 reload、前端是打包静态产物、`/api` 转发交给 Nginx。两套并存、互不影响，本地开发照旧 `./run.sh`。
