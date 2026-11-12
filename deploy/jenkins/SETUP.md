# AskSourceRAG × Jenkins 部署接入指南

本目录配合仓库根的 [`Jenkinsfile`](../../Jenkinsfile) 与 [`deploy/deploy.sh`](../deploy.sh) 使用，采用**策略 A**：Jenkins 只做编排与校验，真正部署动作通过 SSH 在应用服务器上执行 `deploy.sh`（就地 `git pull + docker compose build/up`）。

```
开发者 push → GitHub
                  │ (webhook / 手动)
                  ▼
             Jenkins 编排
   检出 → 后端import检查 → 前端build检查
                  │ SSH(app-server-ssh)
                  ▼
        应用服务器执行 deploy/deploy.sh <REF>
   fetch→切版本→compose build→up -d→本地健康校验(失败自动回滚)
```

---

## 1. 前置条件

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
- **别把 Jenkins 放应用机**：2C4G 内存已被业务占满，CI 并发构建会挤垮服务。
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
