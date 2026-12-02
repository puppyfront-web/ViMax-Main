#!/usr/bin/env bash
# 回滚到上一次成功部署的镜像 tag（锚点由 deploy.sh 写入 .rollback.env）。
set -euo pipefail
cd "$(dirname "$0")/.."

ENV_FILE="data/.rollback.env"
if [ ! -f "$ENV_FILE" ]; then
  echo "rollback: no anchor file ($ENV_FILE)" >&2
  exit 1
fi
# shellcheck disable=SC1090
source "$ENV_FILE"
if [ -z "${PREV_IMAGE_TAG:-}" ]; then
  echo "rollback: empty anchor" >&2
  exit 1
fi

# VIMAX_ROLLBACK 标记本次 deploy 为回滚：deploy.sh 不再写锚点、失败也不再递归回滚。
export VIMAX_ROLLBACK=1
exec bash scripts/deploy.sh "$PREV_IMAGE_TAG"
