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

  if [ "${AM_UPDATE_REEXEC:-}" != "1" ]; then
    echo "==> Pulling latest code"
    before=$(git rev-parse HEAD)
    git pull --ff-only
    after=$(git rev-parse HEAD)
    if [ "$before" = "$after" ]; then
      echo "    Already up to date (rebuilding anyway)."
    else
      git --no-pager log --oneline "$before..$after" | sed 's/^/    /'
      # Bash already loaded this (old) script into memory. If the pull changed it,
      # run the new version instead, or new steps (e.g. new services) are skipped.
      if ! git diff --quiet "$before" "$after" -- update.sh; then
        echo "==> update.sh itself changed; running the new version"
        AM_UPDATE_REEXEC=1 exec bash "$PWD/update.sh" "$@"
      fi
    fi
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
    services=(docker-proxy app portal)  # docker-proxy too: its permissions change with updates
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

  echo "==> Waiting for the admin app and the user portal"
  local base_path healthy="" svc
  base_path=$(grep -E '^BASE_PATH=' .env | cut -d= -f2- | tr -d "'\"" || true)
  for _ in $(seq 1 45); do
    healthy=1
    for svc in app portal; do
      [ "$("${compose[@]}" ps --format '{{.Health}}' "$svc" 2>/dev/null)" = "healthy" ] || healthy=""
    done
    [ -n "$healthy" ] && break
    sleep 2
  done
  "${compose[@]}" ps app portal
  if [ -z "$healthy" ]; then
    for svc in app portal; do
      if [ "$("${compose[@]}" ps --format '{{.Health}}' "$svc" 2>/dev/null)" != "healthy" ]; then
        echo
        echo "!! $svc did not become healthy. Last log lines:"
        "${compose[@]}" logs --tail 40 "$svc" || true
      fi
    done
    exit 1
  fi
  if curl -fsS -o /dev/null "http://127.0.0.1:8001/healthz"; then
    echo "    OK: user portal answers on http://127.0.0.1:8001 (point your Cloudflare Tunnel here)."
  else
    echo "!! The user portal does not answer on http://127.0.0.1:8001."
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
