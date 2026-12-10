#!/usr/bin/env bash
# FloodWatch - one-shot setup for a fresh cloud VM (Ubuntu 22.04/24.04 or Debian 12)
#
#   git clone https://github.com/<you>/cpc357-flood-warning.git
#   cd cpc357-flood-warning
#   bash scripts/setup_vm.sh
#
# Installs Docker, creates cloud/.env with random MQTT passwords, writes the
# Mosquitto password file and starts the stack (Mosquitto, MongoDB, ingestor, web).
# Safe to run again: it keeps an existing .env and just rebuilds/restarts.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_DIR/cloud"

echo "==> 0/4 Swap (small VMs such as the free-tier e2-micro have only 1 GB RAM)"
MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$MEM_MB" -lt 2000 ] && ! swapon --show | grep -q .; then
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  echo "    added 2 GB swap"
fi

echo "==> 1/4 Docker"
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sudo sh
fi
sudo systemctl enable --now docker >/dev/null 2>&1 || true

echo "==> 2/4 Secrets (cloud/.env)"
if [ ! -f .env ]; then
  cp .env.example .env
  sed -i "s/^NODE_MQTT_PASS=.*/NODE_MQTT_PASS=$(openssl rand -hex 8)/" .env
  sed -i "s/^CLOUD_MQTT_PASS=.*/CLOUD_MQTT_PASS=$(openssl rand -hex 12)/" .env
  echo "    created .env with random passwords"
else
  echo "    keeping existing .env"
fi
set -a; . ./.env; set +a

echo "==> 3/4 Mosquitto users (floodnode, floodcloud)"
# rm first: newer mosquitto_passwd refuses "-c" on an existing file, so re-runs would fail
sudo docker run --rm -v "$PWD/mosquitto/config:/mosquitto/config" eclipse-mosquitto:2.0.18 sh -c \
  "rm -f /mosquitto/config/passwd && \
   mosquitto_passwd -b -c /mosquitto/config/passwd floodnode '$NODE_MQTT_PASS' && \
   mosquitto_passwd -b /mosquitto/config/passwd floodcloud '$CLOUD_MQTT_PASS' && \
   chmod 0600 /mosquitto/config/passwd /mosquitto/config/acl"

echo "==> 4/4 Start the stack"
sudo docker compose up -d --build
sudo docker compose restart mosquitto >/dev/null   # reload the password file

echo "==> Health check"
sleep 8
sudo docker compose ps --format '{{.Service}}: {{.Status}}'
for svc in mosquitto ingestor web mongo; do
  if ! sudo docker compose ps --status running --services | grep -qx "$svc"; then
    echo "--- $svc is NOT running, last log lines:"
    sudo docker compose logs --no-color --tail 25 "$svc"
  fi
done
sudo docker compose logs --no-color --tail 8 mosquitto

# Optional clean slate, e.g. after testing with the simulator: on GCP, set the VM metadata key
# purge-before to an ISO time (2026-12-10T04:00:00Z) and reset the VM. Older readings, alerts and
# commands are deleted, plus nodes not seen since then. Runs once per value (marker file).
PURGE_BEFORE="$(curl -fs -m 3 -H 'Metadata-Flavor: Google' \
  http://metadata.google.internal/computeMetadata/v1/instance/attributes/purge-before || true)"
if [ -n "$PURGE_BEFORE" ]; then
  MARKER=".purged-$(printf '%s' "$PURGE_BEFORE" | tr -c 'A-Za-z0-9' '_')"
  if [ -f "$MARKER" ]; then
    echo "==> Data purge before $PURGE_BEFORE already done"
  else
    echo "==> Deleting data older than $PURGE_BEFORE"
    for attempt in 1 2 3 4 5; do
      if sudo docker compose exec -T mongo mongosh --quiet floodwatch --eval "
           const t = new Date('$PURGE_BEFORE');
           if (isNaN(t.getTime())) { print('purge-before is not a valid date'); quit(2); }
           printjson({
             readings: db.readings.deleteMany({ts: {\$lt: t}}).deletedCount,
             alerts:   db.alerts.deleteMany({ts: {\$lt: t}}).deletedCount,
             commands: db.commands.deleteMany({ts: {\$lt: t}}).deletedCount,
             nodes:    db.nodes.deleteMany({last_seen: {\$lt: t}}).deletedCount });"; then
        touch "$MARKER"; echo "FLOODWATCH_PURGE_DONE"; break
      fi
      echo "    MongoDB not ready yet (attempt $attempt), retrying in 5 s"; sleep 5
    done
  fi
fi

IP="$(curl -s -m 3 -H 'Metadata-Flavor: Google' \
  http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip \
  || true)"
[ -z "$IP" ] && IP="$(curl -s -m 5 https://ifconfig.me || echo '<VM_EXTERNAL_IP>')"

PORT_SUFFIX=""
if [ -n "${WEB_PORT:-}" ] && [ "${WEB_PORT}" != "80" ]; then PORT_SUFFIX=":${WEB_PORT}"; fi

cat <<EOF

FloodWatch is running.
  Dashboard : http://$IP$PORT_SUFFIX
  MQTT      : $IP:1883

Put these in firmware/flood_node/secrets.h on each NodeMCU:
  #define MQTT_HOST "$IP"
  #define MQTT_USER "floodnode"
  #define MQTT_PASS "$NODE_MQTT_PASS"

Simulator from any computer:
  python simulator/sim_nodes.py --host $IP --password $NODE_MQTT_PASS

Logs:   sudo docker compose -f $REPO_DIR/cloud/docker-compose.yml logs -f
EOF
