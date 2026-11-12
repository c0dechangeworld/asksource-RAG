# AskSourceRAG × Jenkins 部署接入指南

本目录配合仓库根的 [`Jenkinsfile`](../../Jenkinsfile) 与 [`deploy/deploy.sh`](../deploy.sh) 使用，采用 **SSH 远程执行模型**：Jenkins 只做编排与校验，真正部署动作通过 SSH 在目标机执行 `deploy.sh`（就地 `git pull + docker compose build/up`）。

- **单机部署**（Jenkins 与应用同机，当前采用）：见下面「第 0 节」，`APP_HOST=host.docker.internal`。
- **双机部署**（Jenkins 独立机）：见 1~9 节，`APP_HOST` 填应用机内网 IP。

```
开发者 push → GitHub
                  │ (webhook / 手动)
                  ▼
             Jenkins 编排
   检出(取 SHA) → SSH 目标机跑 deploy.sh → 外部健康校验
                  │
                  ▼
        deploy/deploy.sh <REF>：fetch→切版本→compose build→up -d→健康校验(失败自动回滚)
```

---

## 0. 单机安装（Jenkins 与应用同处一台服务器 —— 当前采用）

> 前提认知：本机 2C4G 已被 MySQL+backend+nginx 占满，同机跑 Jenkins 属**资源紧平衡**。以下 4 条防护务必全部做到，否则一次构建高峰可能把业务 OOM 拖死。

### 0.1 必备防护（三件事）

```bash
# ① 加 2G swap（构建峰值兜底，防直接 OOM kill 业务；重启失效需持久化见下）
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

# ② 内存现状自查（确保有余量）
free -h
```

- ③ Jenkins 内存已在 `docker-compose.jenkins.yml` 里封顶：`mem_limit: 1g` + `JAVA_OPTS -Xmx768m`。
- ④ 并发已禁：`Jenkinsfile` 的 `disableConcurrentBuilds()`，且全局 executor 数请在 UI 里设为 **1**（Manage Jenkins → Systems → # of executors = 1）。

### 0.2 建部署用户并授权

```bash
sudo useradd -m -s /bin/bash deploy
sudo usermod -aG docker deploy
sudo chown -R deploy:deploy /opt/asksourcerag

# 生成 Jenkins→宿主机 的专用密钥（无口令，供容器内自动 SSH）
ssh-keygen -t ed25519 -N '' -f jenkins_deploy_key
sudo -u deploy mkdir -p /home/deploy/.ssh
cat jenkins_deploy_key.pub | sudo tee -a /home/deploy/.ssh/authorized_keys
sudo chmod 700 /home/deploy/.ssh && sudo chmod 600 /home/deploy/.ssh/authorized_keys
```

### 0.3 启动 Jenkins

```bash
# 管理口令用环境变量注入（不落盘）
export JENKINS_ADMIN_PASSWORD='你的强口令'
# --build 会在构建期用 jenkins-plugin-cli 把插件打进镜像（见 Dockerfile + plugins.txt）
docker compose -f deploy/jenkins/docker-compose.jenkins.yml up -d --build
# 若构建期下载插件慢/失败（默认走官方源），可切清华源重建：
#   export JENKINS_UPDATE_CENTER=https://mirrors.tuna.tsinghua.edu.cn/jenkins/updates/update-center.json
#   docker compose -f deploy/jenkins/docker-compose.jenkins.yml up -d --build
docker logs asr_jenkins | grep -i 'initialAdminPassword'   # 若 wizard 仍需验证码
docker exec asr_jenkins cat /var/jenkins_home/secrets/initialAdminPassword
```

### 0.4 访问 UI（端口只绑 127.0.0.1，走 SSH 隧道，绝不开公网 8080）

在你自己的电脑（不是服务器上）建隧道：

```bash
ssh -N -L 8080:localhost:8080 ubuntu@<服务器公网IP>
# 然后浏览器打开  http://localhost:8080   用 admin / JENKINS_ADMIN_PASSWORD 登录
```

### 0.5 Jenkins 初始化配置（在 UI 里）

1. **插件已预置进镜像**（Pipeline / SSH Agent / Credentials Binding，见 `deploy/jenkins/plugins.txt`）：初始化向导走到「Customize Jenkins / 安装插件」这一步时，直接选 **Select plugins to install 并取消全部勾选**（或 Install 时不额外选）→ 完成即可，**无需再联网下载**。若某插件仍缺失，再到 Manage Jenkins → Plugins 单独补装。
2. 建两个 **SSH Username with private key** 凭据：
   - `github-ssh`：私钥=能只读拉 GitHub 的 key（建议仓库 Deploy Key read-only）。
   - `app-server-ssh`：私钥=上面 `jenkins_deploy_key` 的内容（Username 填 `deploy`）。
3. `Jenkinsfile` 已按单机填好 `APP_HOST=host.docker.internal`、`APP_USER=deploy`，一般**无需改**。
4. 新建 **Pipeline** 任务，Script Path = `Jenkinsfile`，SCM 用 `github-ssh` 拉本仓库。
5. **Build with Parameters** 跑一次：应依次绿过「检出 → 部署到宿主机 → 外部健康校验」。

> 若健康校验通过但你想验证回滚：把 `DEPLOY_REF` 填一个较早的 commit SHA 再跑，`deploy.sh` 会切过去重建。

---

## 1. 前置条件（双机场景）

- 一台独立机器/VM 跑 Jenkins（**不要**装在那台 2C4G 应用机上，避免构建抢占内存把业务 OOM）。
- 应用服务器已完成 [deploy/README.md](../README.md) 的部署初始化（已 `git clone` 到 `/opt/asksourcerag`，`.env`、`backend/keys/` 就位，`docker compose up -d` 正常）。
- Jenkins 插件（Manage Jenkins → Plugins）：**Pipeline**、**SSH Agent**、**Credentials Binding**；可选 **GitHub Integration**（做 webhook 触发）。

---

## 2. 准备两把 SSH 密钥/凭据

Jenkins → Manage Jenkins → Credentials → (Global) Add Credentials，类型均选 **SSH Username with private key**：

| 凭据 ID | 用途 | 私钥来源 |
|---|---|---|
| `github-ssh` | 只读拉取 GitHub 仓库 | 建议用仓库 **Deploy Key（read-only）** 对应私钥 |
| `app-server-ssh` | 登录应用服务器的部署用户 | 下面第 3 步生成的 `deploy` 用户专用 key |

> 也可用 GitHub 用户名密码 + Token 走 HTTPS 凭据替代 `github-ssh`，二选一。

---

## 3. 应用服务器：建部署专用用户

以 root 或有 sudo 权限者操作：

```bash
# 1) 建用户 deploy 并授予 docker 权限（deploy.sh 要跑 docker compose）
sudo useradd -m -s /bin/bash deploy
sudo usermod -aG docker deploy

# 2) 保证仓库属于该用户可操作（deploy.sh 里有 git checkout/reset）
sudo chown -R deploy:deploy /opt/asksourcerag

# 3) 授权 Jenkins 的公钥：把 app-server-ssh 对应公钥写入
sudo -u deploy mkdir -p /home/deploy/.ssh
sudo -u deploy bash -c 'echo "<app-server-ssh 的公钥>" >> /home/deploy/.ssh/authorized_keys'
sudo chmod 700 /home/deploy/.ssh && sudo chmod 600 /home/deploy/.ssh/authorized_keys
```

生成一把专用 key 给 Jenkins 用（在 Jenkins 机器或本机）：

```bash
ssh-keygen -t ed25519 -C "jenkins-deploy" -f jenkins_deploy_key
# 私钥 jenkins_deploy_key → 填进 Jenkins 凭据 app-server-ssh
# 公钥 jenkins_deploy_key.pub → 上面第 3 步写入 authorized_keys
```

首次连通性验证（在 Jenkins 机器上）：

```bash
ssh -i jenkins_deploy_key deploy@<应用服务器IP> 'cd /opt/asksourcerag && whoami && docker --version'
```

---

## 4. 修改 Jenkinsfile 里的占位值

打开仓库根 `Jenkinsfile` 的 `environment` 段，按实际替换：

- `APP_HOST` / `HEALTH_URL` 中的 `your.server.ip` → 应用服务器地址（内网 IP 即可）
- `APP_USER` 若不用 `deploy` 改成实际用户
- `DEPLOY_DIR` 若非 `/opt/asksourcerag` 改成实际路径
- 凭据 ID 若与第 2 步不同步改 `GITHUB_CRED` / `APP_CRED`

---

## 5. 创建 Jenkins Job（Pipeline from SCM）

1. New Item → **Pipeline**，命名如 `asksourcerag-deploy`。
2. Pipeline definition 选 **Pipeline script from SCM** → Git：
   - Repository URL：`git@github.com:17628485335/asksource-RAG.git`，凭据选 `github-ssh`
   - Branch：`main`
   - Script Path：**Jenkinsfile**
3. 保存。首次可 **Build with Parameters** 手动跑一次，验证各阶段。

### 5.1 「Pipeline script from SCM」是如何找到并执行 Jenkinsfile 的

Jenkins 并不是凭空知道项目里有 `Jenkinsfile`，而是**先按 SCM 配置把代码拉下来，再按 Script Path 去读那个文件**。理解这条依赖链对排障很关键：

```
Repository URL + Credentials + Branch  ──▶  ① 检出（clone/fetch 到 Jenkins 自己的 workspace）
                                                   │
Script Path（相对仓库根）             ──▶  ② 在检出结果里定位该文件
                                                   │
                                                   ▼  ③ 读出内容，交给 Pipeline 引擎执行 stages
```

- **Script Path 是「相对于仓库根目录」的路径**：填 `Jenkinsfile` 即读 `仓库根/Jenkinsfile`；若在子目录要写成 `deploy/Jenkinsfile`。找不到会报 `Could not find any Jenkinsfile`。
- **它读的是远端仓库当前分支里已提交的版本**，不是本地 Mac、也不是服务器 `/opt/asksourcerag` 上的文件。本地改了 Jenkinsfile 但没 `git push` 到 `main`，Jenkins 看不到。
- **第①步（拉代码）是前置依赖**：`Repository URL` 连通性校验、以及整个构建，都先依赖 `github-ssh` 凭据能拉下仓库。**拉取失败时报错来自①，与②的 Script Path 无关**（例如 `Permission denied (publickey)` / `error in libcrypto` 都属于①的凭据/私钥问题）。
- **轻量检出（Lightweight Checkout）**：为读 Jenkinsfile 这一步，Jenkins 默认只单独取回 Script Path 那个文件（仍用同一套 SCM 凭据），不必整仓下载；但凭据不通/文件取不到时，错误同样归到①。

---

## 6. push 自动触发（可选）

任选其一：

- **GitHub Webhook**（推荐）：仓库 Settings → Webhooks → Add webhook
  - URL：`http://<jenkins地址>/github-webhook/`
  - Content type：`application/json`
  - 事件选 *Push*（分支过滤 main）
  - Jenkins Job 里配 GitHub hook trigger for GITScm polling。
- **Poll SCM**：Job → Triggers → Poll SCM，日程如 `H/5 * * * *`（每 5 分钟查一次）。

---

## 7. 日常使用与回滚

- **正常发布**：合并到 `main` → webhook 触发 → 部署 `main` 最新 commit。
- **指定版本 / 回滚**：Build with Parameters，把 `DEPLOY_REF` 填成目标 commit SHA（或 tag）。
  - `deploy.sh` 会切到该 ref 重建；`Jenkinsfile` 的**健康校验**失败时，`deploy.sh` **自动回滚**到 `.deployed_sha` 记录的上一个良好版本。
- **手动等价命令**（不依赖 Jenkins，直接上服务器）：
  ```bash
  sudo -u deploy bash -c 'cd /opt/asksourcerag && ./deploy/deploy.sh main'
  ```
- 查看当前线上版本：`cat /opt/asksourcerag/.deployed_sha`

---

## 8. 安全与注意

- **密钥不入库**：`.env`、`backend/keys/`、`data/`、`backup/` 均被 `.gitignore` 排除，`git pull/reset` 不会带到服务器也不会被 Jenkins 覆盖——服务器上这两样只本地维护。
- **最小权限**：`deploy` 用户只给 docker 组，不给 sudo root；`github-ssh` 用只读 Deploy Key。
- **资源隔离（首选） vs 同机（当前）**：理想是 Jenkins 独立机避免与业务抢资源；若像现在这样同机部署，务必落实第 0 节的 swap + 内存封顶 + 单执行器，并避开业务高峰时段触发构建。
- **并发保护**：`Jenkinsfile` 已设 `disableConcurrentBuilds()`，避免两次部署互相踩。
- 若启用了 Milvus（当前仅预留），其 profile 不在这条流水线里，需另配或手动 `--profile milvus`。

---

## 9. 故障排查

| 症状 | 排查 |
|---|---|
| `Permission denied (publickey)` 连服务器 | `app-server-ssh` 私钥/公钥不匹配；`authorized_keys` 权限须 600、`.ssh` 须 700 |
| `deploy.sh: Permission denied` | `git pull` 后未带执行位：服务器上 `chmod +x deploy/deploy.sh` 并 `git update-index --chmod=+x deploy/deploy.sh` 提交一次 |
| `docker: permission denied` | `deploy` 用户没进 docker 组（第 3 步），加入后需重连会话 |
| 健康校验一直失败并回滚 | 看 `docker compose logs backend`；多半是 alembic 迁移或 `.env` 里 `DATABASE_URL` 问题 |
| git reset 冲突/脏工作区 | 服务器上有本地改动：`git status` 检查，清掉非跟踪产物或 `git stash` 后重试 |

---

## 10. 应用日志（落盘）

前后端日志**同时**走 stdout（`docker logs` 仍可查）和宿主机文件（重建不丢）。文件均按大小轮转（单文件 10MB，保留 5 份）。

### 10.1 一次性权限准备（在服务器上执行，deploy 无 sudo，需 ubuntu 做一次）
容器内后端以 **uid=10001** 写 `./logs/backend`，该目录必须对其可写：
```bash
cd /opt/asksourcerag
sudo mkdir -p logs/backend logs/nginx
sudo chown -R 10001:10000 logs/backend      # 后端日志目录归 appuser
sudo chown -R deploy:deploy logs/nginx      # nginx 主进程以 root 写，保持可写即可
```
> 日志目录已被 `.gitignore` 排除（`/logs/`），不会随 `git pull/reset` 丢失或被覆盖。
> **即使权限漏配也不会让服务挂**：`log_config` 写不进文件会自动降级为仅 stdout，`docker logs` 照常可看。

### 10.2 日志文件位置
```
logs/backend/app.<pid>.log     # 后端全量（含 uvicorn 访问/异常 traceback）
logs/backend/error.<pid>.log   # 后端仅 ERROR 及以上 ← 查报错首选
logs/nginx/access.log          # 前端访问日志
logs/nginx/error.log           # 前端错误日志(warn+)
```
uvicorn 跑 2 个 worker，故日志按 **pid 分片**（避免多进程轮转互踩），查错时一并 grep 多个 error 文件即可。

### 10.3 查看 / 排查
```bash
# 后端报错
grep -r . /opt/asksourcerag/logs/backend/error.*.log | tail -50
# nginx 错误
tail -f /opt/asksourcerag/logs/nginx/error.log
# 两种方式仍可：docker logs asr_backend / asr_frontend
```
日志级别通过 `.env` 的 `LOG_LEVEL`（默认 INFO）调整；本地开发时文件落在 `backend/logs/`（同样已忽略）。
