#!/usr/bin/env bash
# Pull the latest code, rebuild and restart. Agents keep running and keep their data.
# Usage: ~/agent-manager/update.sh
set -euo pipefail

main() {
  cd "$(dirname "$(readlink -f "$0")")"

  if ! docker info >/dev/null 2>&1; then
    echo "Cannot talk to Docker. Run: sudo usermod -aG docker \$USER && newgrp docker"
    exit 1
  fi
  [ -f .env ] || { echo "No .env found. Run ./setup.sh first."; exit 1; }

  echo "==> Pulling latest code"
  before=$(git rev-parse HEAD)
  git pull --ff-only
  after=$(git rev-parse HEAD)
  if [ "$before" = "$after" ]; then
    echo "    Already up to date (rebuilding anyway)."
  else
    git --no-pager log --oneline "$before..$after" | sed 's/^/    /'
  fi

  local base=(docker compose -f deploy/docker-compose.yml --env-file .env)
  local compose
  # Tailscale mode if setup.sh chose it, or if Caddy isn't part of this install.
  if grep -q '^SITE_ADDRESS=tailscale$' .env || [ -z "$("${base[@]}" ps -aq caddy 2>/dev/null)" ]; then
    compose=(docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.tailscale.yml --env-file .env)
    services=(app)
    echo "==> Mode: Tailscale"
  else
    compose=("${base[@]}")
    services=()
    echo "==> Mode: public (Caddy)"
  fi

  echo "==> Building and restarting"
  "${compose[@]}" up -d --build "${services[@]}"

  echo "==> Waiting for the app"
  local base_path
  base_path=$(grep -E '^BASE_PATH=' .env | cut -d= -f2- | tr -d "'\"" || true)
  for _ in $(seq 1 30); do
    if [ "$("${compose[@]}" ps --format '{{.Health}}' app 2>/dev/null)" = "healthy" ]; then
      break
    fi
    sleep 2
  done
  "${compose[@]}" ps app

  docker image prune -f >/dev/null 2>&1 || true
  echo
  echo "Done. The site is at ${base_path}/ on your usual address."
}

main "$@"
exit
