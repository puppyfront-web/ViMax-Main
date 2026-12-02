#!/usr/bin/env bash
# ECS 一次性初始化（幂等，可重复执行）：Docker + Compose、镜像加速、
# 容器日志上限、部署目录。
# 用法: REGISTRY_MIRRORS="https://<加速器地址> https://<备用>" bash setup-server.sh [/opt/vimax]
set -euo pipefail

DEPLOY_PATH="${1:-/opt/vimax}"

if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sh
fi

# 多源容灾：单一加速源失效会拖垮所有部署（国内无 VPN 场景实测）
if [ -n "${REGISTRY_MIRRORS:-}" ]; then
  MIRROR_JSON="$(printf '%s\n' $REGISTRY_MIRRORS | sed 's|.*|"&"|' | paste -sd, -)"
else
  MIRROR_JSON=""
fi

mkdir -p /etc/docker
cat > /etc/docker/daemon.json <<EOF
{
  "registry-mirrors": [$MIRROR_JSON],
  "log-driver": "json-file",
  "log-opts": { "max-size": "10m", "max-file": "3" }
}
EOF
systemctl restart docker

docker compose version >/dev/null 2>&1 || { echo "docker compose >= 2.24 required" >&2; exit 1; }
mkdir -p "$DEPLOY_PATH"
echo "server ready, deploy path: $DEPLOY_PATH"
