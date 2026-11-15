#!/usr/bin/env bash
# Interactive first-time setup: writes .env, builds and starts the stack.
# Usage: ./setup.sh
set -euo pipefail
cd "$(dirname "$0")"

COMPOSE=(docker compose -f deploy/docker-compose.yml --env-file .env)
TS_COMPOSE=(docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.tailscale.yml --env-file .env)

# Locate the tailscale CLI. It is not always on PATH (e.g. snap installs under
# sudo, Synology packages) and is sometimes only inside a Docker container.
TS=()
find_tailscale() {
  # A tailscaled started with --socket=... (e.g. userspace install) needs the
  # same --socket on every CLI call.
  local sock
  sock=$(ps -eo args 2>/dev/null | grep '[t]ailscaled' | grep -o -- '--socket[= ][^ ]*' | head -1 | sed 's/--socket[= ]//')
  local sockarg=()
  [ -n "$sock" ] && sockarg=(--socket="$sock")
  if [ -n "${TAILSCALE_BIN:-}" ]; then TS=("$TAILSCALE_BIN" "${sockarg[@]}"); return 0; fi
  local p tsd
  p=$(command -v tailscale 2>/dev/null || true)
  # The CLI usually sits next to the running tailscaled binary.
  tsd=$(ps -eo args 2>/dev/null | grep '[t]ailscaled' | awk '{print $1}' | head -1)
  [ -n "$tsd" ] && tsd="$(dirname "$tsd")/tailscale"
  for c in "$p" "$tsd" "$HOME/.local/bin/tailscale" /usr/bin/tailscale /usr/sbin/tailscale /usr/local/bin/tailscale /snap/bin/tailscale \
           /var/packages/Tailscale/target/bin/tailscale /opt/tailscale/tailscale; do
    if [ -n "$c" ] && [ -x "$c" ]; then TS=("$c" "${sockarg[@]}"); return 0; fi
  done
  local ctr
  ctr=$(docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null | awk 'tolower($2) ~ /tailscale/ {print $1; exit}')
  if [ -n "$ctr" ]; then TS=(docker exec "$ctr" tailscale); TS_CONTAINER="$ctr"; return 0; fi
  return 1
}

if ! docker info >/dev/null 2>&1; then
  echo "Cannot talk to Docker. Run: sudo usermod -aG docker \$USER && newgrp docker   (or run this script with sudo)"
  exit 1
fi

# Get the app image: the prebuilt one from GitHub Actions if reachable, else build.
get_image() {
  local repo
  repo=$(grep -E '^APP_IMAGE=' .env 2>/dev/null | cut -d= -f2- | tr -d "'\"" || true)
  repo=${repo:-ghcr.io/gnpashi/agent-manager}
  if docker pull -q "${repo}:latest" >/dev/null 2>&1; then
    echo "Using prebuilt image ${repo}:latest"
  else
    echo "Building the app image (first time takes a few minutes)..."
    "${COMPOSE[@]}" build
  fi
}

envval() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d "'\"" || true; }

keep=""
if [ -f .env ] && grep -q '^ADMIN_PASSWORD_HASH=.\$argon2' .env; then
  echo ".env already exists (for example, copied from your old server)."
  read -rp "Keep it and start with it? [Y/n] " ans
  if [[ "$ans" =~ ^[Nn]$ ]]; then
    cp .env ".env.backup.$(date +%s)"
  else
    keep=1
  fi
fi

if [ -n "$keep" ]; then
  base=$(envval BASE_PATH)
  if [ "$(envval ACCESS_MODE)" = "public" ]; then
    mode=2
    site=$(envval SITE_ADDRESS)
  else
    mode=1
    if grep -q '^ACCESS_MODE=' .env; then :; else printf '\nACCESS_MODE=tailscale\n' >> .env; fi
    find_tailscale && echo "Using tailscale: ${TS[*]}" || true
  fi
  get_image
else

# --- access mode ---
echo
echo "How will you reach the website?"
echo "  1) Tailscale only (private, no open ports needed)"
echo "  2) Public internet with HTTPS (needs ports 80 and 443 open)"
read -rp "Choose [1]: " mode
mode=${mode:-1}

if [ "$mode" = "1" ]; then
  if find_tailscale; then
    echo "Using tailscale: ${TS[*]}"
  else
    echo "Note: could not find the tailscale command. The site will still be set up;"
    echo "you will get the one command to run at the end."
  fi
  site="tailscale"
else
  ip=$(curl -fsS -4 --max-time 5 https://api.ipify.org || true)
  default_site=""
  [ -n "$ip" ] && default_site="${ip//./-}.sslip.io"
  echo
  echo "Website address. Press Enter for the free address based on your server IP,"
  echo "or type your own domain (its DNS must already point to this server)."
  read -rp "Address [${default_site}]: " site
  site=${site:-$default_site}
  [ -n "$site" ] || { echo "No address given"; exit 1; }
fi

# --- sub-path ---
read -rp "Path to serve the site under [/manager] (type / for the root): " base
base=${base:-/manager}
base="/${base#/}"; base="${base%/}"

# --- admin password ---
while true; do
  read -rsp "Choose an admin password (min 10 chars): " pw; echo
  read -rsp "Repeat password: " pw2; echo
  [ "$pw" = "$pw2" ] || { echo "Passwords do not match, try again."; continue; }
  [ ${#pw} -ge 10 ] || { echo "Too short, try again."; continue; }
  break
done

# Compose needs a .env to exist before it can build/run anything.
[ -f .env ] || cp .env.example .env

echo
get_image

echo "Generating secrets..."
secrets=$(PW="$pw" "${COMPOSE[@]}" run --rm --no-deps -T -e PW app python -c '
import os, secrets
from argon2 import PasswordHasher
from cryptography.fernet import Fernet
print(PasswordHasher().hash(os.environ["PW"]))
print(secrets.token_urlsafe(48))
print(Fernet.generate_key().decode())
')
hash=$(sed -n 1p <<<"$secrets")
session=$(sed -n 2p <<<"$secrets")
fernet=$(sed -n 3p <<<"$secrets")
[[ "$hash" == \$argon2* ]] || { echo "Failed to generate secrets:"; echo "$secrets"; exit 1; }

cat > .env <<EOF
SITE_ADDRESS=${site}
BASE_PATH=${base}
ACCESS_MODE=$([ "$mode" = "1" ] && echo tailscale || echo public)

ADMIN_USERNAME=admin
ADMIN_PASSWORD_HASH='${hash}'

SESSION_SECRET=${session}
# Encrypts agent API keys and bot tokens. Back this file up; do not lose this key.
SECRETS_KEY=${fernet}

PICOCLAW_IMAGE=ghcr.io/sipeed/picoclaw:v0.3.1
MAX_AGENTS=15
AGENT_MEM_LIMIT=128m
AGENT_CPUS=0.5
EOF
chmod 600 .env
fi

echo "Starting..."
if [ "$mode" = "1" ]; then
  "${COMPOSE[@]}" stop caddy >/dev/null 2>&1 || true
  "${TS_COMPOSE[@]}" up -d app portal
  # Prefer running tailscale as the current user: a user-level tailscaled
  # (custom --socket, TS_SOCKET, userspace install) is not visible under sudo.
  SUDO=""
  if [ ${#TS[@]} -gt 0 ] && [ "$(id -u)" != 0 ] && ! "${TS[@]}" status >/dev/null 2>&1; then
    SUDO="sudo"
  fi
  serve_args=(--bg); [ -n "$base" ] && serve_args+=(--set-path "$base")
  manual="tailscale serve ${serve_args[*]} 8000   (add sudo only if tailscale needs it)"
  if [ ${#TS[@]} -eq 0 ]; then
    echo
    echo "The app is running on this server at http://127.0.0.1:8000${base}/"
    echo "To publish it on your tailnet, run (with the full path to tailscale if needed):"
    echo "    $manual"
    echo "Find the tailscale binary with:  which tailscale || sudo find / -name tailscale -type f 2>/dev/null"
  elif [ -n "${TS_CONTAINER:-}" ] && [ "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$TS_CONTAINER")" != "host" ]; then
    echo
    echo "Tailscale runs in the container '$TS_CONTAINER' without host networking, so it"
    echo "cannot reach 127.0.0.1:8000 on the host. Either run that container with"
    echo "network_mode: host, or install tailscale on the host, then run:"
    echo "    $manual"
  elif ! $SUDO "${TS[@]}" serve "${serve_args[@]}" 8000; then
    echo
    echo "tailscale serve failed. In the Tailscale admin console (DNS page) enable"
    echo "MagicDNS and HTTPS Certificates, then run:  $manual"
    exit 1
  else
    echo
    echo "Done. Open https://<this-server>.<tailnet>.ts.net${base}/ from any device on your tailnet:"
    $SUDO "${TS[@]}" serve status || true
  fi
  echo "Username: admin"
else
  "${COMPOSE[@]}" up -d
  echo
  echo "Done. Open:  https://${site}${base}/"
  echo "Username:    admin"
  echo "(The HTTPS certificate can take up to a minute the first time. Ports 80 and 443 must be open.)"
fi
echo "Logs: docker compose -f deploy/docker-compose.yml logs -f app"
