#!/usr/bin/env bash
# ECS 端部署入口：CI 经 ssh 调用，也可手动执行。
# 用法: bash scripts/deploy.sh <image-tag> [--migrate]
# 时序：磁盘治理 → 回滚锚点 → （--migrate：先备份再迁移，失败即中止、旧容器保持
# 运行）→ pull + up → /health 探活（失败打印日志并自动回滚到锚点版本）→ 镜像治理
# → 幂等安装每日备份 cron。手动回滚用 scripts/rollback.sh。
set -euo pipefail

IMAGE_TAG="${1:?usage: bash scripts/deploy.sh <image-tag> [--migrate]}"
MIGRATE="${2:-}"
cd "$(dirname "$0")/.."

export IMAGE_TAG
COMPOSE="docker compose -f docker-compose.yml -f docker-compose.prod.yml"
APP_SERVICES="api web worker-image worker-video worker-concat worker-pipeline worker-audio"
APP_REPOS=(vimax-api vimax-web vimax-worker vimax-worker-ffmpeg vimax-worker-agents)

# .env 里的 ACR 前缀（治理按仓库前缀过滤，只清本项目可重拉的镜像）
ACR_PREFIX="$(
  awk -F= '/^ACR_REGISTRY=/{r=$2} /^ACR_NAMESPACE=/{n=$2} END{printf "%s/%s", r, n}' .env
)"

# 只保留本项目每个镜像仓库最近 3 个 tag；正被容器引用的 docker 会拒绝删除，属预期。
prune_app_images() {
  local repo
  for repo in "${APP_REPOS[@]}"; do
    docker images "${ACR_PREFIX}/${repo}" --format '{{.ID}} {{.CreatedAt}}' \
      | sort -k2,3 -r | awk 'NR>3 {print $1}' \
      | xargs -r -n1 docker rmi 2>/dev/null || true
  done
}

# ── 磁盘治理（一切拉取之前）：机器曾因旧镜像堆积磁盘写满（99%，连部署脚本
# 都写不进）。镜像只清本项目可从 ACR 重拉的；容器日志超 200M 直接截断。──
echo "===== 磁盘状态（治理前） ====="
df -h / | tail -n 1
prune_app_images
find /var/lib/docker/containers -name '*-json.log' -size +200M \
  -exec truncate -s 0 {} \; 2>/dev/null || true
echo "===== 磁盘状态（治理后） ====="
df -h / | tail -n 1

$COMPOSE up -d postgres redis

# data/ 被 rsync 排除（--delete 不触碰，跨部署存活），锚点、备份与 cron 日志都落这里。
mkdir -p data

# 回滚锚点：记录部署前正在运行的 tag，首次部署 / 容器未跑时跳过。
# 回滚部署（VIMAX_ROLLBACK=1）不写锚点：避免把锚点污染成刚失败的 tag，
# 也让"回滚再失败"不再递归触发回滚。
PREV_TAG="$(docker ps --filter name=api --format '{{.Image}}' | head -1 | sed 's/.*://')"
if [ -z "${VIMAX_ROLLBACK:-}" ] && [ -n "$PREV_TAG" ] && [ "$PREV_TAG" != "$IMAGE_TAG" ]; then
  echo "PREV_IMAGE_TAG=$PREV_TAG" > data/.rollback.env
fi

if [ "$MIGRATE" = "--migrate" ]; then
  # 迁移前快照：备份失败即中止部署，旧版本容器保持运行；快照可按文档恢复。
  bash scripts/backup-db.sh "pre-migrate-${IMAGE_TAG}"
  $COMPOSE --profile migrate run --rm migrate
fi

deploy_apps() {
  $COMPOSE pull $APP_SERVICES
  $COMPOSE up -d --remove-orphans
  # compose up -d 立即返回，容器冷启动需要时间：轮询 60s。
  for _ in $(seq 1 30); do
    if $COMPOSE exec -T api wget -qO- http://127.0.0.1:3005/health >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  $COMPOSE ps || true
  $COMPOSE logs --tail 80 api || true
  return 1
}

if ! deploy_apps; then
  echo "deploy failed: api /health not ready within 60s (tag: $IMAGE_TAG), rolling back" >&2
  if [ -n "${VIMAX_ROLLBACK:-}" ]; then
    echo "rollback deploy also failed (tag: $IMAGE_TAG), manual recovery needed" >&2
  else
    bash scripts/rollback.sh || echo "WARNING: rollback failed, manual recovery needed" >&2
  fi
  exit 1
fi

# 部署成功后再清一次：运行中的新镜像始终在最新 3 个之内，防逐步堆积。
prune_app_images

# 幂等安装每日备份 cron（每次部署重写同一行，ECS 重装后随部署自动恢复）。
CRON_LINE="30 3 * * * cd $(pwd) && bash scripts/backup-db.sh daily >> data/backup-cron.log 2>&1"
( crontab -l 2>/dev/null | grep -v "scripts/backup-db.sh" || true; echo "$CRON_LINE" ) | crontab -

$COMPOSE ps
echo "deployed tag: $IMAGE_TAG"
