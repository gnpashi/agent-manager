#!/usr/bin/env bash
# Interactive first-time setup: writes .env, builds and starts the stack.
# Usage: ./setup.sh
set -euo pipefail
cd "$(dirname "$0")"

COMPOSE=(docker compose -f deploy/docker-compose.yml --env-file .env)

if ! docker info >/dev/null 2>&1; then
  echo "Cannot talk to Docker. Run: sudo usermod -aG docker \$USER && newgrp docker   (or run this script with sudo)"
  exit 1
fi

if [ -f .env ] && grep -q '^ADMIN_PASSWORD_HASH=.\$argon2' .env; then
  read -rp ".env already exists. Overwrite it? [y/N] " ans
  [[ "$ans" =~ ^[Yy]$ ]] || { echo "Keeping existing .env"; exit 0; }
  cp .env ".env.backup.$(date +%s)"
fi

# --- site address ---
ip=$(curl -fsS -4 --max-time 5 https://api.ipify.org || true)
default_site=""
[ -n "$ip" ] && default_site="${ip//./-}.sslip.io"
echo
echo "Website address. Press Enter for the free address based on your server IP,"
echo "or type your own domain (its DNS must already point to this server)."
read -rp "Address [${default_site}]: " site
site=${site:-$default_site}
[ -n "$site" ] || { echo "No address given"; exit 1; }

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
echo "Building the app image (first time takes a few minutes)..."
"${COMPOSE[@]}" build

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

echo "Starting..."
"${COMPOSE[@]}" up -d

echo
echo "Done. Open:  https://${site}"
echo "Username:    admin"
echo "(The HTTPS certificate can take up to a minute the first time. Ports 80 and 443 must be open.)"
echo "Logs:        docker compose -f deploy/docker-compose.yml logs -f"
