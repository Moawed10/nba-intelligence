#!/bin/sh
# One-time setup of a fresh Ubuntu 24.04 server for NBA Intelligence. Run as root:
#   sh deploy/server-setup.sh
# Installs Docker and rclone from Ubuntu's own packages, turns on automatic security updates,
# opens only SSH, HTTP and HTTPS, and adds swap so image builds fit on a small server.
# It turns off SSH password logins only when root already has an SSH key, so it can't lock you out.
set -eu

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get upgrade -y
apt-get install -y docker.io docker-compose-v2 rclone ufw unattended-upgrades curl git
systemctl enable --now docker
dpkg-reconfigure -f noninteractive unattended-upgrades

ufw allow OpenSSH
ufw allow 80/tcp
ufw allow 443/tcp
ufw allow 443/udp
ufw --force enable

if [ ! -f /swapfile ]; then
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo "/swapfile none swap sw 0 0" >> /etc/fstab
fi

if [ -s /root/.ssh/authorized_keys ]; then
  printf "PasswordAuthentication no\nPermitRootLogin prohibit-password\n" \
    > /etc/ssh/sshd_config.d/10-keys-only.conf
  systemctl reload ssh
  echo "SSH now accepts keys only"
else
  echo "No SSH key for root yet: password logins left on. Add a key, then run this again." >&2
fi

docker --version
docker compose version
echo "Server ready. Next: docs/hosting.md, step 4."
