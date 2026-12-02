#!/usr/bin/env bash
# Postgres 备份：宿主机运行，经 compose exec 走正在运行的 postgres 服务。
# 用法: bash scripts/backup-db.sh [标签]
#   标签区分备份来源：pre-migrate-<sha>（迁移前快照）、daily（定时任务）。
# 环境变量: BACKUP_DIR 默认 data/backups；BACKUP_KEEP 默认 30。
# 恢复: gunzip < 备份.sql.gz | docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T postgres psql
set -euo pipefail

LABEL="${1:-manual}"
cd "$(dirname "$0")/.."
BACKUP_DIR="${BACKUP_DIR:-data/backups}"
BACKUP_KEEP="${BACKUP_KEEP:-30}"
COMPOSE="docker compose -f docker-compose.yml -f docker-compose.prod.yml"

mkdir -p "$BACKUP_DIR"

# 刚 up -d 后健康检查可能未通过，等 pg_isready 就绪再导出（最长 60s）。
for i in $(seq 1 30); do
  if $COMPOSE exec -T postgres sh -c 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"' >/dev/null 2>&1; then
    break
  fi
  if [ "$i" -eq 30 ]; then
    echo "ERROR: postgres 未就绪，放弃备份" >&2
    exit 1
  fi
  sleep 2
done

STAMP="$(date +%Y%m%d-%H%M%S)"
FILE="$BACKUP_DIR/${LABEL}-${STAMP}.sql.gz"

echo "Backing up -> $FILE"
$COMPOSE exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" --no-owner --no-privileges "$POSTGRES_DB"' \
  | gzip > "$FILE"

# 半截/损坏的备份比没有更危险：gzip 完整性 + 体积下限双校验后才算成功。
gzip -t "$FILE"
SIZE="$(stat -c%s "$FILE")"
if [ "$SIZE" -lt 64 ]; then
  echo "ERROR: 备份文件仅 ${SIZE} 字节，疑似空库导出失败，已保留现场供排查" >&2
  exit 1
fi

# 超出保留份数的旧备份按时间从旧到新清理。
OLD_BACKUPS="$(ls -1t "$BACKUP_DIR"/*.sql.gz 2>/dev/null | tail -n +$((BACKUP_KEEP + 1)) || true)"
if [ -n "$OLD_BACKUPS" ]; then
  printf '%s\n' "$OLD_BACKUPS" | while IFS= read -r old; do
    echo "Pruning old backup: $old"
    rm -f "$old"
  done
fi

echo "Backup OK ($SIZE bytes, keep latest $BACKUP_KEEP)"
