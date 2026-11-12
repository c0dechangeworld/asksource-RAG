#!/usr/bin/env bash
# AskSourceRAG 数据库备份脚本 —— 建议配 cron 每天执行一次
# 用法:
#   ./deploy/backup.sh            备份到 ./backup/，默认保留最近 14 天
#   KEEP_DAYS=30 ./deploy/backup.sh   自定义保留天数
set -euo pipefail

# 切到仓库根（脚本在 deploy/ 下）
cd "$(dirname "$0")/.."

# 读取 .env 拿 DB_NAME（compose 插值用不到，这里显式 source）
if [[ -f .env ]]; then
    set -a; . ./.env; set +a
fi
DB_NAME="${DB_NAME:-asksource}"
KEEP_DAYS="${KEEP_DAYS:-14}"

OUT_DIR="backup"
mkdir -p "$OUT_DIR"
TS="$(date +%Y%m%d_%H%M%S)"
FILE="${OUT_DIR}/${DB_NAME}_${TS}.sql.gz"

echo "→ 备份数据库 ${DB_NAME} 到 ${FILE} ..."

# 在 db 容器内用 root 密码（该密码是容器环境变量，天然不进本次命令历史）执行 mysqldump。
# --single-transaction: InnoDB 一致性快照，不锁表
# --routines/--triggers: 带存储过程与触发器
# 通过管道直接 gzip，避免明文 SQL 落中间文件
docker compose exec -T db sh -c \
    'exec mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" \
       --single-transaction --routines --triggers --set-gtid-purged=OFF \
       --default-character-set=utf8mb4 "$MYSQL_DATABASE"' \
    | gzip > "$FILE"

# 基本校验：非空且能列出 gzip 内容
if [[ ! -s "$FILE" ]] || ! gzip -t "$FILE" 2>/dev/null; then
    echo "✗ 备份文件疑似损坏: $FILE" >&2
    exit 1
fi

SIZE="$(du -h "$FILE" | cut -f1)"
echo "✓ 备份完成: ${FILE} (${SIZE})"

# 清理超期本地备份
find "$OUT_DIR" -name "${DB_NAME}_*.sql.gz" -mtime "+${KEEP_DAYS}" -print -delete

cat <<'TIP'

⚠ 提醒：本脚本只把备份存在本机 ./backup/。磁盘坏了会和数据库一起没。
   请务必再把 backup/ 同步到对象存储（OSS/COS）或另一台机器，例如：
     - ossutil cp -r backup/ oss://your-bucket/asr-backup/
     - rsync -az backup/ user@other-host:/path/asr-backup/
TIP
