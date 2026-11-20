# AskSourceRAG 云服务器部署手册（2C4G 单机 · Docker Compose · 自建 MySQL）

本手册对应仓库里已生成的这套编排文件：

| 文件 | 作用 |
|---|---|
| `docker-compose.yml` | 编排 db / backend(api) / chunk-svc / vector-svc / frontend 五个服务 |
| `.env.example` | 环境变量模板（数据库密码、密钥、worker 数、服务间共享密钥等） |
| `backend/{api,chunk,vector}_service/Dockerfile` + `backend/docker-entrypoint.sh` | **三个镜像、三份 requirements**：`SERVICE_ROLE=api\|chunk\|vector` 固化在各自镜像里，依赖归属见下表；alembic 只随 api 镜像，仅它启动前跑 `alembic upgrade head` |
| `frontend/Dockerfile` | 前端多阶段：`pnpm build` 产物 → Nginx 镜像 |
| `deploy/nginx.conf` | Nginx：SPA 静态托管 + `/api/` 反代后端（前后端同域） |
| `deploy/backup.sh` | 每日 `mysqldump` 备份脚本 |

架构一览：

```
用户 ──80/443──▶ frontend(Nginx) ──/api/──▶ backend(api, uvicorn x2) ──▶ db(MySQL 8)
                  └─ 静态 dist              │  只读挂载 keys/            ▲
                                             │ HTTP 触发（只传 ID）        │ 三方共用
                                             ▼                           │
                                    chunk-svc:8001 ──HTTP──▶ vector-svc:8002
                                    解析+切分落行           逐批嵌入 + Milvus 唯一出口
                                                          └──▶ Milvus(独立服务器)
```

摄取链路的内存隔离是拆服务的全部目的：**解析 OOM 只会带走 chunk-svc**，接口、已落库的
切片、向量写入都不受牵连（拆分动机见 [ingest_contract](../backend/common/core/ingest_contract.py)）。

### 依赖归属（三份 requirements 各装什么）

| 依赖 | api | chunk | vector | 依据 |
|---|---|---|---|---|
| `fastapi` `uvicorn[standard]` `sqlalchemy[asyncio]` `aiomysql` `pydantic-settings` `httpx` | ✓ | ✓ | ✓ | 三进程都要跑 ASGI、读写 MySQL、发/收服务间 HTTP |
| `alembic` | ✓ | — | — | 表结构只归 api：三进程同时 upgrade 会互踩 `alembic_version`（alembic 无跨进程锁） |
| `PyJWT` `argon2-cffi` `email-validator` | ✓ | — | — | 只有 api 签发/校验令牌、哈希密码、用 `EmailStr` |
| `cryptography` | ✓ | — | ✓ | api 加密嵌入端点 api_key，vector 解开它（同一个 `SECRET_KEY`）；chunk 不读任何密文 |
| `python-docx` `python-pptx` `openpyxl` `pymupdf4llm` `rapidocr` | — | ✓ | — | 解析族只随 chunk（rapidocr 常驻 ~300MB 只占它那份配额） |
| `pymilvus` | — | — | ✓ | Milvus 出口收敛到 vector，api 的删向量动作转调它 |

本机开发一次装全：`pip install -r backend/requirements-dev.txt`（它 `-r` 引上表三份 + pytest）；
镜像里只装自己那一份，装漏了构建后 import 期就崩——归属不再靠注释自觉。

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

后端 [security.py](../backend/api_service/security.py) 用私钥签发、公钥验签（只随 api 镜像；另一半天静态密钥加解密在 [crypto.py](../backend/common/core/crypto.py)，api 与 vector 共用），密钥从 `backend/keys/` 读取，且 compose 以**只读卷**挂载，不进镜像。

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
| `SECRET_KEY` | 非 JWT 随机密钥；**同时是嵌入端点 api_key 的 Fernet 派生密钥** | `python3 -c "import secrets;print(secrets.token_urlsafe(48))"` |
| `INTERNAL_API_TOKEN` | api↔chunk↔vector 的服务间共享密钥 | `python3 -c "import secrets;print(secrets.token_urlsafe(32))"` |

`SECRET_KEY` 必须在 **api 与 vector 两个服务间保持一致**（compose 同源注入）：它变了，库里存的嵌入端点密文就解不开，整条向量链路停摆。
chunk-svc 刻意**不注入**这个变量，也不挂 `keys/`——它只读文件、只写 MySQL，不碰任何密文；给它塞主密钥等于白扩大泄露面，所以别「顺手补齐」第三份。
这两个进程启动时还会校验 `SECRET_KEY` 不是代码里那个占位串（`common/core/crypto.ensure_key_configured`），沿用占位值就直接拒起，不会带着弱密钥静默跑。

三个服务地址（`http://chunk-svc:8001` / `http://vector-svc:8002`）**不用手写**——compose 按服务名写死了，容器网络内互达即可；两个内部服务不映射宿主机端口。

`DATABASE_URL` **不用手写**——compose 会用 `DB_USER/DB_PASSWORD/DB_NAME` 自动拼成指向 `db` 服务、走容器内网的地址。
它是代码里**唯一没有默认值**的配置项（`Settings.database_url`）：占位默认的后果不是起不来，而是带一个假口令静默连上可能真实存在的库。本地开发要在 `backend/.env` 显式写它，漏写会在 import 期报错并指出该改哪儿。
`backend/.env` 的分工一并记在这里：只有 `DATABASE_URL`、`SECRET_KEY` 两项写真值，其余稳定项一律吃代码默认——`backend/.env.example` 顶部写了这条分层规矩，里面的 knob 全是注释态，取消注释就等于把同一个值维护成两处。

---

## 5. 构建并启动

```bash
cd /opt/asksourcerag
docker compose build           # 首次会拉基础镜像 + 装依赖 + 前端 pnpm build，较慢
docker compose up -d           # 后台启动；db 健康后 backend 自动跑 alembic 迁移
```

> `build` 会分别为 backend / chunk-svc / vector-svc 各跑一次，产出**三个不同的镜像**（`asr/api`、`asr/chunk`、`asr/vector`）：
> 各自只装自己那一份依赖（解析族只在 chunk、pymilvus 只在 vector、argon2/PyJWT 只在 api），所以三份构建配置**不相同**，也不能靠层缓存互相命中。
> 角色与端口已固化进镜像（`ENV SERVICE_ROLE=`），compose 不再注入 `SERVICE_ROLE`。

查看状态与日志：

```bash
docker compose ps
docker compose logs -f backend     # 应看到「数据库已就绪 → alembic upgrade head → 启动 uvicorn: role=api」
docker compose logs -f chunk-svc   # role=chunk；不跑迁移（表结构只归 api）
docker compose logs -f vector-svc  # role=vector
docker compose logs -f db
```

**验证**：

```bash
curl -i http://127.0.0.1/health            # 期望 {"status":"ok",...}
curl -i http://127.0.0.1/api/auth/v1/...   # 走 Nginx 反代到后端
# 摄取链路只有容器内可达，从 backend 容器里探一下两个对端健康检查：
docker compose exec backend python -c "import httpx;print(httpx.get('http://chunk-svc:8001/health').json())"
docker compose exec backend python -c "import httpx;print(httpx.get('http://vector-svc:8002/health').json())"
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
- `chunk-svc:8001` / `vector-svc:8002` 也不映射：它们只吃容器内网调用，且还要 `X-Internal-Token`。
  不对外监听不等于不用鉴权——被内部误调一次就是真金白银的 embedding 配额。

---

## 9. 日常运维速查

| 场景 | 命令 |
|---|---|
| 改代码后发版 | `git pull && docker compose build && docker compose up -d` |
| 只重建后端三个服务 | `docker compose up -d --build backend chunk-svc vector-svc`（三份 Dockerfile 各建一个镜像；compose 服务名 `backend` 就是 api 镜像） |
| 只重启摄取链路 | `docker compose restart chunk-svc vector-svc`（不影响接口可用性） |
| 只重建前端 | `docker compose up -d --build frontend` |
| 看资源占用 | `docker stats`（关注 chunk-svc 是否逼近 mem_limit，它是内存大户） |
| 进后端容器 | `docker compose exec backend bash` |
| 进 MySQL | `docker compose exec db mysql -u"$DB_USER" -p"$DB_PASSWORD" "$DB_NAME"` |
| 手动跑迁移 | `docker compose exec backend alembic upgrade head`（迁移只属 api 角色） |
| 全部停止（**数据保留在卷**） | `docker compose down` |
| 停止并**删除数据卷**（危险，清空数据库） | `docker compose down -v` |
| 磁盘清理悬空镜像 | `docker image prune -f` |

内存提示：4G 机器上 `db≈1G / chunk-svc≈1G / backend≈512M / vector-svc≈384M / frontend≈128M`（共约 3G，余下留给系统）。

- **chunk-svc 触顶/被 OOM kill 是设计内的失败面**：它杀自己，接口与已落库切片不受影响。先看 `docker compose logs chunk-svc` 里是哪篇文档，把 `.env` 的 `INGEST_LARGE_CONCURRENCY` 保持 1，必要时调低 `UPLOAD_MAX_BYTES` 或置 `OCR_ENABLED=false`（模型常驻 ~300MB）。
- backend 常触顶则把 `.env` 的 `UVICORN_WORKERS` 降为 1 后重建后端。
- **大文档摄取慢，慢在等上游 embedding 往返，不在本机 CPU**。想提速先确认嵌入端点的配额档位，再调根 `.env` 的两个旋钮（只对 vector-svc 生效）：`EMBEDDING_CONCURRENCY` 是单文档并行批数（默认 1=串行）、`EMBEDDING_MAX_INFLIGHT` 是本进程所有文档合计的在飞上限（默认 10，0=不设闸）。**只调大前者不管用也不安全**：多文档并发摄取下它等于把 文档数×K 一起打进限流窗口，429 从偶发变必撞，退避反而更慢；`UVICORN_WORKERS=n` 时实际上限是 n×`MAX_INFLIGHT`（信号量按进程存）。改完 `docker compose up -d --force-recreate vector-svc`。
- 文档停在 `chunked` 不是故障：那是 chunk→vector 交接后的稳定停点（唤醒丢了）。用户重摄一次即可，指纹一致时**只补向量、不重解析**。
- 日志目录 `./logs/{backend,chunk,vector}` 由 Docker 首建新目录时为 root 所有，容器内非 root 写不进去——应用会自动降级为仅 stdout（`docker logs` 仍完整），要落盘就预建并 `chown -R 10001:10000 logs/`。

---

## 10. 上线检查清单（Checklist）

- [ ] `docker compose ps` 五个服务均 `Up`，db 为 `healthy`
- [ ] `curl http://<IP>/health` 返回 ok
- [ ] 注册 → 登录 → 访问受保护接口 → 令牌自动续期，全流程通过
- [ ] 上传一篇文档并点摄取：状态能走到 `parsing → chunking → embedding → ready`（卡在 `chunked` 说明 vector-svc 没醒，重摄一次即可）
- [ ] `.env`、`backend/keys/` 权限为 600/644，且未出现在 `git status`
- [ ] 安全组只开 22/80/443，3306/8000/8001/8002 不对公网
- [ ] 备份 cron 已配置，且**已做过一次恢复演练**
- [ ] 备份同步到 OSS/COS 或异地机器
- [ ] （如上线域名）HTTPS 证书与 301 跳转已生效

---

## 11. 向量库（Milvus Standalone，独立服务器）

**当前形态：专用 2C4G 新服务器跑 Milvus Standalone 三件套，应用机不再有向量库进程**。milvus-lite 已下线（代码、依赖、挂载、配置全部移除）。

### 11.1 架构变迁

- 起步阶段：应用机 2C4G 内存不够，起不了三件套（官方下限 ~4G），所以用进程内文件库 milvus-lite。
- 现状：新购专用向量库服务器，三件套独立部署；应用机只留一个 `http://` 连接串。
- 接入层始终只认 `MILVUS_URI`（lite/server 同一套 `MilvusClient` API），本次切换只改了配置/部署/依赖，业务代码未动。

### 11.2 连接配置（应用机）

| 变量 | 值 | 说明 |
|---|---|---|
| `MILVUS_URI` | `http://<新服务器内网IP>:19530` | 必带 `http(s)://` 与端口，只写 IP 会在启动期被配置护栏拒绝（vector-svc 起不来）。代码默认 `http://localhost:19530`；本地想跑纯 MySQL 链路就在 `backend/.env` 显式写空值 `MILVUS_URI=`——空 = 向量层未启用、所有向量操作 no-op |
| `MILVUS_TOKEN` | `user:password` | 仅 server 开启认证后需要；默认不开认证，靠安全组限源 |
| `MILVUS_COLLECTION_PREFIX` | `kb_` | 不变 |

### 11.3 新服务器部署步骤

1. 安全组：19530 仅放行应用机内网 IP；其余端口（含 etcd/minio）不对任何外部地址开放；建议两台机器同 VPC 同地域。
2. 加 4G swap（2C4G 是官方下限，防 OOM kill）：`fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile`，并追写 `/etc/fstab`。
3. 拷走 `deploy/milvus-server/docker-compose.yml`，同目录建 `.env` 填 `MINIO_ROOT_USER/MINIO_ROOT_PASSWORD`（值独占一行，勿用行内 #）。⚠ 这两个值同时被 milvus 服务读取并透传为 `MINIO_ACCESS_KEY_ID/MINIO_SECRET_ACCESS_KEY`——**对象存储凭据两端必须一致**，否则 Milvus 会拿默认 `minioadmin` 去连自定口令的 MinIO，鉴权失败导致 DataCoord 起不来、容器崩溃重启循环（详见 11.5 排障）。
4. 预建数据目录并按运行用户设属主：`mkdir -p data/milvus data/etcd data/minio`；其中 `data/milvus` 需 `chown -R 1000:1000 data/milvus`（milvus 容器以 uid=1000 运行），`data/etcd`、`data/minio` **保持 root**（对应容器以 root 运行，改动反会搞坏）。
5. `docker compose up -d`；确认三容器都稳定 `Up`，尤其 `docker inspect asr_milvus --format '{{.RestartCount}}'` 应为 0（不再反复重启）。在应用机上验证连通：`curl -v <内网IP>:19530`（TCP 能通即可，gRPC 不响应 HTTP 正文）。
6. 应用机根 `.env` 填 `MILVUS_URI`，`docker compose up -d --force-recreate vector-svc`；**只有 vector-svc 需要这个变量**（Milvus 的读写出口已收敛到它，backend/chunk-svc 不直连向量库），所以不用重建其他服务。vector-svc 日志出现「Milvus 客户端已连接」即打通。
7. 存量：milvus-lite 无历史数据，属**干净切换、无需迁移**；首次有文档摄取时由流水线懒建 collection 并写向量。应用机残留的 `data/milvus-lite/` 可归档删除。

版本线：compose 现锁 **milvus v2.5.27**（2C4G 上更省内存、更稳；与 `pymilvus>=2.5,<3.0` 同代兼容）。**v2.6.x 亦可跑**（11.5 那次崩溃与版本无关），需要 2.6 新特性时把镜像换回 `milvusdb/milvus:v2.6.x` 即可，凭据修复对两版通用。**不要升 3.0**——2.x→3.0 是断点换代（Storage V3/Woodpecker，写入后镜像不可回滚）。

### 11.4 内存预算（新服务器 4G）

`milvus 2.5g + etcd 512m + minio 768m ≈ 3.8g`，靠 swap 兜底；摄取高峰（PDF 解析不在本机，向量写入小批）风险可控。若 9001 控制台不需要，compose 已默认不启用。应用机侧不再装 `milvus-lite`（镜像里连 pymilvus 也只给 vector-svc 用），重建镜像后体积略降。

> 运维提醒：本方案下向量层从“进程内”变“网络依赖”，新服务器宕机 = 摄取/检索的向量链路不可用（MySQL 切片仍在）；健康检查与重启策略（restart: unless-stopped）已内置，备份只需管 `data/` 三目录 + 必要时全量重摄取兜底。

### 11.5 部署踩坑速查（本节均为实测坐实）

- **minio 镜像拉不下来**（`pull access denied` / quay.io `401`）：MinIO 官方已关闭 Docker Hub(`minio/minio`) 与 quay.io 的匿名拉取，两条官方路都失效。改用社区构建版 `pgsty/minio:RELEASE.2026-08-04T00-00-00Z`（标准 MinIO，`server` 子命令与 `MINIO_ROOT_USER/PASSWORD` 不变）；国内直连慢可配 Docker Hub 加速器。
- **asr_milvus 反复重启、etcd/minio 却稳定**（`docker inspect` 得 `oom=false`、`RestartCount` 递增）：日志下游会刷一串迷惑错误——`no available streaming node`、`wal release timeout`、`find no available datacoord`。**真凶看最早的 fatal 行**：`storage/minio_object_storage.go ... failed to check blob bucket exist ... The Access Key Id you provided does not exist`。即对象存储凭据两端不一致（Milvus 用默认 minioadmin 连自定口令 MinIO）。**修复**：给 milvus 服务补 `MINIO_ACCESS_KEY_ID=${MINIO_ROOT_USER}`、`MINIO_SECRET_ACCESS_KEY=${MINIO_ROOT_PASSWORD}`（现 compose 已内置），再 `down`→清空 `data/{milvus,etcd,minio}/*`→`up`。
- **判据**：修好后 `asr_milvus` 稳定 `Up`、`RestartCount=0`、日志出现 `Milvus Proxy ... successfully started`。
- 注意：该凭据坑与版本无关，2.5.x / 2.6.x 同样中招，别误判成版本问题去升降级。

### 11.6 Attu 可视化管理（profile 隔离，默认不启动）

compose 内置可选服务 `attu`（`zilliz/attu:v2.5.12`，贴合 milvus 2.5 线），不拉起时零内存开销。

- 本机（macOS，`~/milvus-local`）：改过仓库 compose 后先重新 `cp` 一份覆盖，再 `docker compose --profile attu up -d`；浏览器开 `http://localhost:3000`，URI 填 `http://host.docker.internal:19530`（连宿主机映射端口；本地未开鉴权，用户名/密码留空）。
- 生产服务器（`/opt/milvus-server`）：同样 `docker compose --profile attu up -d`；**只经 SSH 隧道访问**：本机 `ssh -L 3000:localhost:3000 <服务器>` 后开 `http://localhost:3000`，URI 填 `http://milvus:19530`（容器内网名）。安全组不得对公网放行 3000。
- ⚠ 安全：Attu 是裸 Web 管理面板且当前 Milvus 未开鉴权，任何能访问 3000 的人即可全权操作向量库——仅限 SSH 隧道/内网，用完 `docker compose stop attu` 关掉。
- 版本：milvus 升 2.6 线时同步换 `zilliz/attu:v2.6.x`。

### 11.7 混合检索（dense + BM25）

写向量时同一批行会带上一份正文副本，Milvus 服务端据此建 BM25 稀疏索引；查询两路并行、RRF 融合。**只做到召回**：api 侧的对外检索端点与问答接入尚未存在。

- **schema**：一库一 collection、5 字段——`chunk_id`(INT64 PK) / `vector`(FLOAT_VECTOR，FLAT+COSINE) / `doc_id` / `content`(VARCHAR，开分词) / `sparse_vector`(SPARSE_FLOAT_VECTOR，SPARSE_INVERTED_INDEX+BM25)。后两列由 `Function(content_bm25)` 绑定，写入方**不能自填** `sparse_vector`。
- **为什么正文必须存进 Milvus**：原生 BM25 只有 Function 一条路，而 Function 的输入必须是一张已存在、开了分析器的 VARCHAR 列。实测三条绕法全被拒：insert 省略 `content` → `Insert missed an field 'content'`；手动塞 `sparse_vector` → `unexpected function output field`；不挂 Function 的裸稀疏列不许用 BM25 度量（只能 IP）。零冗余只剩「自己算词权重塞裸稀疏向量」（IDF 与长度归一得在写入时预烘进每一行，等于把语料快照烤死，语料一变全过期）或「全文检索搬出 Milvus」（MySQL FULLTEXT+ngram / PG / ES——冗余只是换地方，且一次查询跨两个系统、排序还得自己融合）。存正文的代价约 +60%/行，读路径不翻倍。
- **分词器 `chinese`（内建 jieba）**：默认的 `standard` 按 unicode 切，对中文等于不切，BM25 退化到近乎无效；`ik` 更细但要在 Milvus 侧装插件，当前没有。该属性只能建表时定，日后要改同样走下面的三步。
- **融合用 RRF 而非加权和**：BM25 分数无上界、COSINE 在 0~1，量纲不可比，只有名次可比；`RETRIEVAL_RRF_K` 是 RRF 的平滑常数，越大越不分高下。
- **检索端点只返 id、不返正文**：`POST /vector/v1/bases/{kb_id}/search`，body `{"query": "...", "top_k": 5}`（经 `X-Internal-Token` 保护，本地未配密钥时自动放行），返回 `[{chunk_id, document_id, score}]`。Milvus 那份 `content` 只是索引副本，展示与喂 LLM 一律回 MySQL 取，且**必须带 `vector_id IS NOT NULL` 过滤**——否则会把没向量的行当检索结果。
- **三个 knob 的作用域只在 vector-svc**：`RETRIEVAL_TOP_K`(5，返回条数)、`RETRIEVAL_CANDIDATE_K`(30，两路各取多少候选，同时是 `top_k` 的上限)、`RETRIEVAL_RRF_K`(60)。真值只在 `common/core/config.py` 一处，`.env.example` 里是注释态，compose 已对 vector-svc 显式透传（compose 不转发未声明变量）。backend / chunk-svc 读不到也不必读。
- **`content` 按字节截断**：Milvus `VARCHAR` 的 `max_length` 算的是**字节**（上限 65535），而 `kb_chunks.content` 是 MEDIUMTEXT，故 `upsert_vectors` 先按 UTF-8 字节切（取 60000 留余量）再 `decode(errors="ignore")`，不留半个汉字。超长切片上的 BM25 是近似匹配——命中不到先查这里，不是分词器。

**schema 迁移必须三步齐全**（本次变更前项目从未建过 collection，所以现在建出来就是新 schema；将来再演进 schema 才走这三步）：

1. drop 目标库 collection：`DELETE /vector/v1/bases/{kb_id}/collection`（或按 `knowledge_bases` 逐库来）。
2. ⚠ `UPDATE kb_chunks SET vector_id = NULL WHERE kb_id = ?`。
3. 重新摄取：指纹一致 → 跳过解析与切分只补向量，但 embedding 是全量重付。

第 2 步是陷阱所在：续跑判据是 `vector_id IS NULL`，只 drop 而不清 MySQL 的记账，重摄会命中「无欠账」直接置 ready，Milvus 从此空着、且任何日志都照不出来。`ensure_collection` 对已存在的 collection 现在会 `describe_collection` 校验（缺稀疏列 / 缺正文列 / 维度不符即报错），并把这三步原文写进报错文案。

> 运维提醒：嵌入源不可用会让整个检索端点 503——BM25 那一路本身不吃 embedding（倒排索引在 Milvus 里），但编排上没留“只走单路”的兜底（那等于静默换召回策略）。反之换嵌入端点后，老库的 dense 分数已无意义：现有拦截只比 dim 不比 model，新向量与老向量不在同一空间却照样能查，务必按既有流程全量重嵌。

---

## 附：开发 vs 生产启动的区别（为什么不能直接用 run.sh 上线）

`run.sh`（项目根与 backend/、frontend/ 各一份）是**开发脚本**：后端带 `--reload`、绑 `127.0.0.1`，前端用 `pnpm dev` 起 Vite dev server（其代理只在开发期生效）。生产改用本套 Docker 编排：后端多 worker 无 reload、前端是打包静态产物、`/api` 转发交给 Nginx。两套并存、互不影响。

本地开发跟拆分前一样只敲一条 `./run.sh`：它会一次拉起 **api(8000) + chunk(8001) + vector(8002) 三个进程**（可用 `./run.sh chunk|vector` 单独重启某一段），并在 `backend/.env` 未写时自动把两个下游地址补成回环地址。只起一个进程不再有“全链路兼作”这个退路：`CHUNK_SERVICE_URL` 为空时摄取端点直接报错，而不是静默卡在 pending。
