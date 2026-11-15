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
  local ts=(docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.tailscale.yml --env-file .env)
  local mode
  mode=$(grep -E '^ACCESS_MODE=' .env | cut -d= -f2- | tr -d "'\"" || true)
  if [ -z "$mode" ]; then
    # Older installs: work it out once, then remember it in .env.
    if grep -q '^SITE_ADDRESS=tailscale$' .env; then
      mode=tailscale
    elif "${base[@]}" ps --format '{{.Ports}}' app 2>/dev/null | grep -q '127.0.0.1:8000'; then
      mode=tailscale
    elif ps -eo comm 2>/dev/null | grep -qx tailscaled; then
      mode=tailscale
    elif [ -n "$("${base[@]}" ps -q --status running caddy 2>/dev/null)" ]; then
      mode=public
    else
      mode=tailscale
    fi
    printf '\nACCESS_MODE=%s\n' "$mode" >> .env
    echo "    Saved ACCESS_MODE=$mode to .env (edit it if this is wrong)."
  fi
  local compose services
  if [ "$mode" = "public" ]; then
    compose=("${base[@]}")
    services=()
    echo "==> Mode: public (Caddy)"
  else
    compose=("${ts[@]}")
    services=(app portal)
    # Caddy is not used in this mode; make sure it isn't holding ports.
    "${base[@]}" stop caddy >/dev/null 2>&1 || true
    echo "==> Mode: Tailscale"
  fi

  # Use the image GitHub Actions built for this exact commit when it exists;
  # otherwise (CI still running, private package, no network) build locally.
  local image_repo
  image_repo=$(grep -E '^APP_IMAGE=' .env | cut -d= -f2- | tr -d "'\"" || true)
  image_repo=${image_repo:-ghcr.io/gnpashi/agent-manager}
  export APP_TAG="sha-$(git rev-parse HEAD)"
  if docker pull -q "${image_repo}:${APP_TAG}" >/dev/null 2>&1; then
    echo "==> Using prebuilt image ${image_repo}:${APP_TAG}"
    "${compose[@]}" up -d --no-build "${services[@]}"
  else
    echo "==> Prebuilt image not available; building locally (takes a few minutes)"
    "${compose[@]}" up -d --build "${services[@]}"
  fi

  echo "==> Waiting for the app"
  local base_path healthy=""
  base_path=$(grep -E '^BASE_PATH=' .env | cut -d= -f2- | tr -d "'\"" || true)
  for _ in $(seq 1 30); do
    if [ "$("${compose[@]}" ps --format '{{.Health}}' app 2>/dev/null)" = "healthy" ]; then
      healthy=1
      break
    fi
    sleep 2
  done
  "${compose[@]}" ps app
  if [ -z "$healthy" ]; then
    echo
    echo "!! The app did not become healthy. Last log lines:"
    "${compose[@]}" logs --tail 40 app || true
    exit 1
  fi
  if [ "$mode" != "public" ]; then
    if curl -fsS -o /dev/null "http://127.0.0.1:8000${base_path}/"; then
      echo "    OK: http://127.0.0.1:8000${base_path}/ answers (this is what tailscale serve forwards to)."
    else
      echo "!! http://127.0.0.1:8000${base_path}/ does not answer."
    fi
  fi

  docker image prune -f >/dev/null 2>&1 || true
  echo
  echo "Done. The site is at ${base_path}/ on your usual address."
}

main "$@"
exit
