#!/usr/bin/env bash
# One-time preparation of a fresh Ubuntu/Debian server for Agent Manager.
# Installs Docker, Tailscale, a firewall, automatic security updates and (on
# small servers) a swap file. Safe to run again.
#
# Usage, from the cloned repo:   sudo ./server-prep.sh            (Tailscale-only access)
#                                sudo ./server-prep.sh --public   (also open ports 80/443)
set -euo pipefail

PUBLIC=""
[ "${1:-}" = "--public" ] && PUBLIC=1

if [ "$(id -u)" != 0 ]; then
  echo "Run with sudo: sudo ./server-prep.sh"
  exit 1
fi
TARGET_USER=${SUDO_USER:-}

. /etc/os-release
case "${ID:-}" in
  ubuntu | debian) ;;
  *) echo "Warning: tested on Ubuntu/Debian only (this is ${PRETTY_NAME:-unknown})." ;;
esac

step() { echo; echo "==> $*"; }

step "System packages and automatic security updates"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y -q
apt-get install -y -q ca-certificates curl git ufw unattended-upgrades
echo 'APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";' > /etc/apt/apt.conf.d/20auto-upgrades

step "Docker"
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sh
else
  echo "Already installed: $(docker --version)"
fi
systemctl enable --now docker >/dev/null
if [ -n "$TARGET_USER" ] && [ "$TARGET_USER" != root ]; then
  usermod -aG docker "$TARGET_USER"
  echo "Added $TARGET_USER to the docker group (log out and back in for it to apply)."
fi

step "Tailscale"
if ! command -v tailscale >/dev/null 2>&1; then
  curl -fsSL https://tailscale.com/install.sh | sh
else
  echo "Already installed: $(tailscale version | head -1)"
fi
systemctl enable --now tailscaled >/dev/null

step "Firewall"
ufw allow OpenSSH >/dev/null
if [ -n "$PUBLIC" ]; then
  ufw allow 80/tcp >/dev/null
  ufw allow 443/tcp >/dev/null
  echo "Allowed SSH, HTTP and HTTPS."
else
  echo "Allowed SSH only (the site is reached over Tailscale)."
fi
ufw --force enable >/dev/null

step "Swap"
mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$(swapon --show | wc -l)" -eq 0 ] && [ "$mem_mb" -lt 3500 ]; then
  # Building the app image needs more than 2 GB RAM at peak.
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  echo "Added a 2 GB swap file (RAM: ${mem_mb} MB)."
else
  echo "Not needed (RAM: ${mem_mb} MB, swap: $(swapon --show --noheadings | wc -l) device(s))."
fi

echo
echo "Done. Next:"
if ! tailscale status >/dev/null 2>&1; then
  echo "  1. sudo tailscale up        (open the link it prints to add this server to your tailnet)"
else
  echo "  1. Tailscale is already connected."
fi
echo "  2. Log out and back in (so you can use docker without sudo)."
echo "  3. cd $(pwd) && ./setup.sh"
