#!/usr/bin/env bash
# Project Athena — one-time setup of a fresh production server.
#
# Built for the Oracle Cloud Always Free Arm VM (VM.Standard.A1.Flex) on
# Ubuntu 24.04 or 22.04. Run it from the repository clone, with sudo:
#
#   sudo ./scripts/prod/setup-server.sh --domain athena.remotelab.live \
#        --email you@example.com
#
# What it does (each step is safe to re-run):
#   1. Installs Docker Engine + the Compose plugin from Docker's apt repo
#      and lets the invoking user run docker without sudo.
#   2. Opens ports 80 and 443 in the VM's own firewall. (Oracle's Ubuntu
#      images ship iptables rules that reject everything but SSH. You must
#      ALSO allow 80/443 in the subnet's security list in the Oracle
#      console; see the guide.)
#   3. Adds a 2 GB swap file and turns on automatic security updates.
#   4. Creates infra/.env.prod with freshly generated secrets, unless it
#      already exists (existing secrets are never overwritten).
#   5. Schedules a nightly database backup (02:30 India time).
#
# It does not start Athena; run ./scripts/prod/athena.sh up afterwards.
set -euo pipefail

DOMAIN=""
EMAIL=""
while [ $# -gt 0 ]; do
    case "$1" in
        --domain) DOMAIN="${2:-}"; shift 2 ;;
        --email)  EMAIL="${2:-}";  shift 2 ;;
        *) echo "unknown option: $1" >&2; exit 1 ;;
    esac
done

if [ "$(id -u)" -ne 0 ]; then
    echo "Run with sudo." >&2
    exit 1
fi
if [ -z "$DOMAIN" ] || [ -z "$EMAIL" ]; then
    echo "usage: sudo $0 --domain athena.example.com --email you@example.com" >&2
    exit 1
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
RUN_AS="${SUDO_USER:-ubuntu}"
ENV_FILE="$ROOT/infra/.env.prod"
export DEBIAN_FRONTEND=noninteractive

echo "==> 1/5 Docker"
if ! command -v docker >/dev/null 2>&1; then
    apt-get update -y
    apt-get install -y ca-certificates curl gnupg
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    . /etc/os-release
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
        > /etc/apt/sources.list.d/docker.list
    apt-get update -y
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker
usermod -aG docker "$RUN_AS"
docker compose version

echo "==> 2/5 Firewall (ports 80, 443)"
apt-get install -y iptables-persistent >/dev/null 2>&1 || true
for rule in "-p tcp --dport 80" "-p tcp --dport 443" "-p udp --dport 443"; do
    # shellcheck disable=SC2086
    if ! iptables -C INPUT $rule -m state --state NEW -j ACCEPT 2>/dev/null; then
        # Insert just above the catch-all REJECT that Oracle's images add.
        # No REJECT rule means nothing blocks these ports here.
        pos="$(iptables -L INPUT --line-numbers -n | awk '$2=="REJECT"{print $1; exit}')"
        if [ -n "$pos" ]; then
            # shellcheck disable=SC2086
            iptables -I INPUT "$pos" $rule -m state --state NEW -j ACCEPT
        fi
    fi
done
netfilter-persistent save >/dev/null 2>&1 || true

echo "==> 3/5 Swap + automatic security updates"
if ! swapon --show | grep -q /swapfile; then
    fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
    swapon /swapfile
    grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
apt-get install -y unattended-upgrades >/dev/null
dpkg-reconfigure -f noninteractive unattended-upgrades >/dev/null

echo "==> 4/5 infra/.env.prod"
if [ -f "$ENV_FILE" ]; then
    echo "exists; leaving secrets as they are"
else
    command -v openssl >/dev/null || apt-get install -y openssl
    pg_pw="$(openssl rand -hex 24)"
    jwt="$(openssl rand -base64 48 | tr -d '\n')"
    # Fernet key: url-safe base64 of 32 random bytes.
    fernet="$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '\n')"
    sed -e "s|^ATHENA_DOMAIN=.*|ATHENA_DOMAIN=$DOMAIN|" \
        -e "s|^ACME_EMAIL=.*|ACME_EMAIL=$EMAIL|" \
        -e "s|^ATHENA_ADMIN_EMAILS=.*|ATHENA_ADMIN_EMAILS=[\"$EMAIL\"]|" \
        -e "s|^ATHENA_POSTGRES_PASSWORD=.*|ATHENA_POSTGRES_PASSWORD=$pg_pw|" \
        -e "s|^ATHENA_JWT_SECRET=.*|ATHENA_JWT_SECRET=$jwt|" \
        -e "s|^ATHENA_CONNECTOR_KEY=.*|ATHENA_CONNECTOR_KEY=$fernet|" \
        "$ROOT/infra/.env.prod.example" > "$ENV_FILE"
    chown "$RUN_AS":"$RUN_AS" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    echo "created with new secrets (keep a private copy of this file)"
fi

echo "==> 5/5 Nightly backup"
backup_dir="$(grep -E '^BACKUP_DIR=' "$ENV_FILE" | cut -d= -f2-)"
backup_dir="${backup_dir:-/opt/athena-backups}"
mkdir -p "$backup_dir"
chown "$RUN_AS":"$RUN_AS" "$backup_dir"
chmod 700 "$backup_dir"
cat > /etc/cron.d/athena-backup <<CRON
# Project Athena nightly database backup, 21:00 UTC = 02:30 IST.
0 21 * * * $RUN_AS $ROOT/scripts/prod/backup.sh >> $backup_dir/backup.log 2>&1
CRON
chmod 644 /etc/cron.d/athena-backup

echo
echo "Done. Log out and back in (so docker works without sudo), then run:"
echo "  cd $ROOT && ./scripts/prod/athena.sh up"
