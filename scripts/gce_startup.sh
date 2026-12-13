#!/bin/bash
# FloodWatch - Compute Engine startup script (runs as root at every boot).
#
# Lets you deploy without SSH: create the VM with this file as its startup
# script and these custom metadata keys:
#   repo-url         https://github.com/<you>/cpc357-flood-warning.git
#   node-mqtt-pass   password the NodeMCU boards use   (floodnode)
#   cloud-mqtt-pass  password the cloud services use   (floodcloud)
#   demo-minutes     optional: run a simulated upstream board on the VM for N minutes
#   purge-before     optional: ISO time; older data is deleted once (see setup_vm.sh)
# The script clones the repository (retrying until it exists), writes
# cloud/.env from the metadata on first boot and runs scripts/setup_vm.sh.
# Progress: /var/log/floodwatch-setup.log and the VM's serial console.

exec > >(tee -a /var/log/floodwatch-setup.log) 2>&1
echo "=== FloodWatch startup $(date -u) ==="

MD=http://metadata.google.internal/computeMetadata/v1/instance/attributes
md() { curl -fs -H "Metadata-Flavor: Google" "$MD/$1"; }

REPO_URL="$(md repo-url)"
export GIT_TERMINAL_PROMPT=0   # fail instead of prompting while the repo does not exist yet
DIR=/opt/cpc357-flood-warning

command -v git >/dev/null || { apt-get update -y && apt-get install -y git; }

# Wait until the repository exists AND contains the project (an empty repo clones fine too)
until [ -f "$DIR/scripts/setup_vm.sh" ]; do
  rm -rf "$DIR"
  if git clone -q "$REPO_URL" "$DIR" && [ -f "$DIR/scripts/setup_vm.sh" ]; then break; fi
  echo "repository not ready yet (missing or empty), retrying in 60 s"
  sleep 60
done

cd "$DIR" || exit 1
git pull --ff-only || true

NODE_PASS="$(md node-mqtt-pass)"
CLOUD_PASS="$(md cloud-mqtt-pass)"
if [ ! -f cloud/.env ] && [ -n "$NODE_PASS" ] && [ -n "$CLOUD_PASS" ]; then
  cp cloud/.env.example cloud/.env
  sed -i "s/^NODE_MQTT_PASS=.*/NODE_MQTT_PASS=$NODE_PASS/" cloud/.env
  sed -i "s/^CLOUD_MQTT_PASS=.*/CLOUD_MQTT_PASS=$CLOUD_PASS/" cloud/.env
fi
# without the metadata keys, setup_vm.sh generates random passwords instead

if bash scripts/setup_vm.sh; then
  echo "FLOODWATCH_SETUP_DONE $(date -u)"
else
  echo "FLOODWATCH_SETUP_FAILED $(date -u)"
  exit 1
fi

# Optional demo data: a simulated upstream board publishes through the real broker (auth + ACL);
# the twin service plays the downstream point
DEMO_MIN="$(md demo-minutes)"
if [ -n "$DEMO_MIN" ] && [ "$DEMO_MIN" -gt 0 ] 2>/dev/null; then
  SIM_PASS="$(grep '^NODE_MQTT_PASS=' cloud/.env | cut -d= -f2)"
  docker rm -f floodwatch-sim >/dev/null 2>&1 || true
  docker run -d --rm --name floodwatch-sim --network cloud_default \
    -v "$DIR/simulator:/sim:ro" python:3.12-slim \
    sh -c "pip install -q paho-mqtt==2.2.0 && timeout ${DEMO_MIN}m python /sim/sim_nodes.py --host mosquitto --password $SIM_PASS --nodes upstream"
  echo "FLOODWATCH_DEMO_STARTED for $DEMO_MIN minutes"
fi
