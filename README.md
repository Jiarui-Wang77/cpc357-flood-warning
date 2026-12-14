# FloodWatch: IoT Flash-Flood Early Warning for Urban Drains

CPC357 IoT Architecture & Smart Applications, Universiti Sains Malaysia.
Contributes to **UN Sustainable Development Goal 11, target 11.5**: reduce deaths, the number of people affected and the economic losses caused by disasters, including water-related disasters.

FloodWatch monitors the water level in urban monsoon drains at two points along the same drain. Each point is a NodeMCU ESP8266 with an ultrasonic level sensor, a rain sensor and a temperature/humidity sensor. Every node raises a local alarm (LEDs, buzzer, servo flood gate) even without internet, and streams its readings over MQTT to a cloud VM. In the cloud, the readings are analysed for **rate of rise**, **time-to-danger** and **upstream → downstream propagation**. As a result, the downstream area gets a warning *before* its own water level becomes dangerous. A live web dashboard shows every node, the history, alerts and statistics, and lets an operator control the gate and the buzzer remotely.

> **Prototype scope.** The design has two monitoring points, but our team built **one physical node**, the upstream one. The parts were limited, and the second board would be identical. The **downstream point is a virtual node** that runs in the cloud (`cloud/ingestor/twin.py`). It follows the real upstream readings with a flow delay and uses the same MQTT topics, JSON and alarm logic as the firmware. The dashboard labels it *Virtual*. A second board can replace it with no code change: flash the same firmware with `NODE_ID "downstream"` and set `TWIN_ENABLED=0`.

![FloodWatch dashboard during a simulated storm test run (upstream from the simulator, downstream from the virtual node)](docs/dashboard.jpg)

## Features

- **Edge alarm with hysteresis**: three levels (NORMAL / WARNING / DANGER) shown with green, yellow and red LEDs and a buzzer pattern. The servo gate closes automatically at DANGER. All of this keeps working when Wi-Fi or the cloud is down.
- **Accurate level sensing**: each reading is the median of 5 ultrasonic pings, corrected for the speed of sound using the DHT22 temperature (v = 331.3 + 0.606·T m/s).
- **MQTT with security**: username/password per role, a topic ACL (nodes may only publish their own data and read commands), retained status and a Last Will message for instant offline detection.
- **Cloud analytics** (ingestor):
  - least-squares rise rate over the last 3 minutes
  - estimated minutes until the danger level
  - a risk level that combines the water level, the trend, rain and the state of the upstream node
  - hysteresis and a minimum hold time, so alerts do not flap
- **Dashboard**:
  - city-wide status banner, plus a card per node with a level gauge, trend, time-to-danger, rain, air conditions and gate state
  - live and 24-hour charts, an alert log that explains *why*, 24-hour statistics and CSV export
- **Remote control**: gate auto/open/close, mute buzzer, test alarm. Every command is sent over MQTT (QoS 1) and recorded in an audit log.
- **Virtual downstream node (digital twin)**: a cloud service that plays the second monitoring point from the real upstream data, with a configurable flow delay (default 90 s) and gain, and accepts the same commands as a board.
- **Simulator** for testing and demos without hardware, and an automated test suite (unit, integration and end-to-end with a real broker).

## Architecture

![System architecture](docs/architecture.svg)

| Layer | Components |
|---|---|
| Perception / edge | NodeMCU ESP8266 (1 built, at the upstream point), HC-SR04-compatible ultrasonic (RCWL-9610A), MH-RD rain plate + LM393, DHT22, LEDs, buzzer, SG90 servo; downstream point played by a virtual node in the cloud |
| Network | Wi-Fi 2.4 GHz, MQTT 3.1.1 on port 1883, JSON payloads |
| Cloud / processing | GCP Compute Engine e2-micro VM, Docker Compose: Eclipse Mosquitto 2, Python ingestor, virtual downstream node (twin), MongoDB 7, Flask web app |
| Application | Web dashboard (desktop and mobile), REST API, CSV export |

### MQTT topics

| Topic | Direction | QoS | Payload |
|---|---|---|---|
| `flood/<node>/telemetry` | node → cloud | 0 | reading every 5 s or on any change (see below) |
| `flood/<node>/status` | node → cloud | 1, retained | `{"node":"upstream","online":true,"ip":"…","fw":"1.0.0"}`; the Last Will sends `online:false` |
| `flood/<node>/cmd` | cloud → node | 1 | `{"cmd":"gate","value":"open\|close\|auto"}`, `{"cmd":"mute","minutes":10}`, `{"cmd":"unmute"}`, `{"cmd":"test"}` |

Example telemetry:

```json
{"node":"upstream","name":"Upstream drain","seq":812,"uptime_s":4061,
 "distance_cm":17.6,"level_cm":12.4,"level_pct":41.3,"rain_raw":402,"rain_pct":61,"raining":true,
 "temp_c":28.9,"hum_pct":86.0,"state":"WARNING","gate":"open","gate_mode":"auto","muted":false,
 "rssi":-61,"cfg":{"height_cm":30,"warn_cm":10,"danger_cm":18}}
```

### Virtual downstream node

The prototype has one board, so the downstream point is simulated in the cloud by the `twin` service:

- It subscribes to `flood/upstream/telemetry` (as the `floodcloud` user, because the ACL stops field nodes from reading telemetry) and to `flood/downstream/cmd`.
- **Water level**: the upstream level from `TWIN_LAG_S` seconds ago (default 90 s), times `TWIN_GAIN` (default 0.9), never below a 1 cm base level. Example: upstream jumps to 20 cm at 10:00:00, so the virtual downstream reaches 18 cm at about 10:01:30. Without fresh upstream data it stays at the base level.
- **Rain, temperature, humidity**: the upstream's current values, because the same storm covers both points.
- **Edge logic**: the same NORMAL / WARNING / DANGER state machine with 1 cm hysteresis as the firmware; the gate closes automatically at DANGER; `gate`, `mute`, `unmute` and `test` commands work.
- It publishes every 5 s, plus at once after a command, and announces itself with `ip: "virtual node (cloud)"` and `fw: "twin-1.0"`, so the dashboard and the data clearly mark it as virtual.

In a demo: pour water under the real sensor → upstream goes to WARNING/DANGER → the dashboard warns the downstream point straight away (cloud rule: the upstream is at WARNING or worse) → about 90 s later the downstream level rises too.

The virtual node shows the cloud analytics and the two-point design; it is not a measurement of a second drain. A real deployment needs one physical node per point.

## Hardware

Quantities are for the one node we built; a full deployment uses one set per monitoring point.

| Part | Qty | Why it was chosen |
|---|---|---|
| NodeMCU V3 (ESP8266, ESP-12E) | 1 | Built-in Wi-Fi, 3.3 V logic, enough GPIO; one board per monitoring point |
| HC-SR04-compatible ultrasonic sensor (RCWL-9610A board) | 1 | Non-contact level measurement: nothing touches dirty drain water, 2–400 cm range, about 3 mm resolution. This version runs on 3.3 V, so its echo goes straight into the ESP8266 |
| MH-RD rain plate + LM393 board | 1 | Detects rain onset and intensity, the cause of flash floods, minutes before the level rises |
| DHT22 | 1 | Temperature for speed-of-sound correction of the ultrasonic reading, plus humidity context |
| Green / yellow / red LED + 150 Ω | 3 | Clear local warning that anyone can understand (150–330 Ω all work; 150 Ω gives about 9 mA) |
| Active buzzer module (low-level trigger, "低电平触发") | 1 | Audible alarm for people nearby |
| SG90 micro servo | 1 | Prototype of an automatic flood gate / culvert barrier |
| Mini breadboard, female–female and male–female jumper wires, USB data cable | — | Prototyping and power; one breadboard row is a shared ground |

### Wiring

![Wiring diagram](docs/wiring.svg)

| Part | Pin | NodeMCU |
|---|---|---|
| Ultrasonic (RCWL-9610A) | VCC / Trig / Echo / GND | 3V / D5 / **D6 (direct)** / G |
| Rain board | VCC / GND / AO | 3V / G / A0 |
| DHT22 module | + / out / − | 3V / D4 / ground row |
| SG90 servo | red / orange / brown | **VU (5 V)** / D1 / ground row |
| Buzzer module | VCC / I/O / GND | 3V / D2 / G |
| LEDs (+150 Ω to GND) | green / yellow / red | D0 / D7 / D8 |

Notes from the build:

- The NodeMCU V3 has three `3V` and five `G` pins. When they run out, one breadboard row wired to a `G` pin serves as a shared ground (in our build: the DHT22 and the servo).
- Wire the ultrasonic sensor straight to the NodeMCU pins (female–female jumpers): sharing breadboard rows made it easy to put Echo in the same row as 3V, which keeps D6 HIGH and gives `NO ECHO` forever.
- A **classic 5 V-only HC-SR04** needs VU (5 V) on VCC and a 1 kΩ / 2 kΩ divider on Echo (5 V × 2/3 ≈ 3.3 V), never a direct connection to D6.
- The servo must be on VU (5 V); on 3.3 V it is too weak.

Pins were chosen to be boot-safe: D3, D4 and D8 are ESP8266 strapping pins, so only parts that keep them in the right state at power-up are connected there.

## Repository layout

```
firmware/
  hardware_test/      wiring check and calibration sketch (no network)
  flood_node/         node firmware: flood_node.ino, config.h, secrets.example.h
cloud/
  docker-compose.yml  Mosquitto + MongoDB + ingestor + web
  mosquitto/config/   broker config and ACL
  ingestor/           MQTT -> analytics -> MongoDB (analytics.py, ingestor.py);
                      twin.py: the virtual downstream node
  web/                Flask REST API + dashboard (templates/, static/)
simulator/            sim_nodes.py: simulated boards in a rain storm (tests and demos)
scripts/setup_vm.sh   one-shot cloud VM setup
scripts/gce_startup.sh  VM startup script: clone + setup with no SSH
tests/                pytest suite + end-to-end test with a real broker
docs/                 architecture and wiring diagrams, screenshots
```

## Setup

### 1. Cloud (Google Cloud Platform)

The stack fits the **Compute Engine free tier**: one `e2-micro` VM in `us-central1`, `us-west1` or `us-east1`, with a 30 GB standard disk. The setup script adds swap and MongoDB uses a small cache, so 1 GB of RAM is enough. Latency from Malaysia (about 200 ms) does not matter for 5-second telemetry.

1. Open **Cloud Shell**, the `>_` icon in the Google Cloud console, and create the VM and the firewall rule:
   ```bash
   gcloud services enable compute.googleapis.com
   gcloud compute instances create floodwatch-vm --zone=us-central1-a --machine-type=e2-micro \
     --image-family=ubuntu-2404-lts-amd64 --image-project=ubuntu-os-cloud \
     --boot-disk-size=30GB --boot-disk-type=pd-standard --tags=floodwatch
   gcloud compute firewall-rules create floodwatch-allow --allow=tcp:80,tcp:1883 \
     --target-tags=floodwatch --description="FloodWatch dashboard (80) and MQTT (1883)"
   ```
2. Install the stack on the VM:
   ```bash
   gcloud compute ssh floodwatch-vm --zone=us-central1-a --command \
     "git clone https://github.com/<your-account>/cpc357-flood-warning.git && cd cpc357-flood-warning && bash scripts/setup_vm.sh"
   ```
   The script adds swap, installs Docker, generates random MQTT passwords in `cloud/.env`, creates the broker users and starts the four containers. At the end it prints the dashboard URL, and the `MQTT_HOST` / `MQTT_PASS` values for the firmware. To see these values again later:
   ```bash
   gcloud compute ssh floodwatch-vm --zone=us-central1-a --command "cat cpc357-flood-warning/cloud/.env"
   ```
3. Open `http://<VM external IP>/` to see the dashboard.

**Without Cloud Shell or SSH (console only).** Create the firewall rule under **VPC network → Firewall** (target tag `floodwatch`, source `0.0.0.0/0`, TCP `80,1883`). Then create the VM under **Compute Engine → Create instance** with these settings:

- `e2-micro` in `us-central1-a`, an Ubuntu 24.04 LTS boot disk on a 30 GB standard persistent disk, no backups, network tag `floodwatch`
- **Advanced → Automation → Startup script**: paste the content of `scripts/gce_startup.sh`
- **Advanced → Metadata**: add `repo-url` (this repository's `.git` URL), plus `node-mqtt-pass` and `cloud-mqtt-pass` (passwords of your choice). Optionally add `demo-minutes` (for example `20`): the VM then runs a simulated upstream board for that long after every boot (the virtual node plays downstream), which is handy for a demo without hardware. Remove it once the real board is connected, because the simulator uses the same node ID

On boot, the VM clones the repository and runs `setup_vm.sh` by itself. It logs its progress to `/var/log/floodwatch-setup.log` and to the serial console.

**Clean slate before a demo.** To delete old test or simulator data without SSH, add the metadata key `purge-before` with an ISO time (for example `2026-12-10T04:20:00Z`) and reset the VM. On the next boot, `setup_vm.sh` deletes readings, alerts and commands older than that time, plus nodes not seen since. It runs once per value.

The VM's external IP is ephemeral: it stays the same while the VM runs, but can change after a stop/start. If it changes, update `MQTT_HOST` in the firmware, or reserve a static IP.

To protect the dashboard with a login, set `DASHBOARD_PASSWORD` in `cloud/.env` and run `sudo docker compose up -d` in `cloud/` again. To use MongoDB Atlas instead of the local container, set `MONGO_URI`. If you prefer a faster VM closer to Malaysia, use `--zone=asia-southeast1-b --machine-type=e2-small --boot-disk-type=pd-balanced`; this one is billed per hour.

### 2. Arduino IDE (on your computer)

1. Install **Arduino IDE 2.x**.
2. In **File → Preferences → Additional boards manager URLs**, add
   `https://arduino.esp8266.com/stable/package_esp8266com_index.json`.
3. In **Boards Manager**, install **esp8266 by ESP8266 Community** (tested with 3.1.2).
4. In **Library Manager**, install:
   - **PubSubClient** by Nick O'Leary (2.8.0)
   - **ArduinoJson** by Benoit Blanchon (7.4.x)
   - **DHT sensor library** by Adafruit (1.4.x), together with its dependency **Adafruit Unified Sensor**
5. Select **Tools → Board → NodeMCU 1.0 (ESP-12E Module)** and the board's COM port. If no port appears, install the CH340 USB driver (or CP210x for boards with a CP2102 chip).

### 3. Hardware test and calibration

1. Wire one node as in the diagram above. Open `firmware/hardware_test/hardware_test.ino` and upload it. Open the Serial Monitor at **115200** baud.
2. Check the outputs:
   - LEDs light in turn and the servo sweeps.
   - The buzzer test tells you which `BUZZER_ACTIVE_LOW` / `BUZZER_USE_TONE` setting to use.
3. Check the inputs:
   - Move your hand under the HC-SR04: the distance should change.
   - Touch the rain plate with a wet finger: `rain_raw` drops.
   - The DHT22 shows the temperature and humidity.
4. Measure **SENSOR_HEIGHT_CM**: the distance from the sensor face to the bottom of the empty container or drain. Note the dry and wet `rain_raw` values (ours: 1024 dry, 570–680 with a few drops, so `RAIN_WET_THRESHOLD` is 850).
5. **After every upload, unplug and replug the USB cable once.** D4 (GPIO2) flickers while the board is being flashed, and that can lock the DHT22 up (`DHT22=NO DATA` / `temp_c: null`) until its power is cycled. A normal power-up is not affected.
6. Pointing the ultrasonic sensor into an open room gives some `NO ECHO` lines (weak echo beyond about 1 m). That is normal; aim it at a flat surface to check it.

### 4. Node firmware

1. In `firmware/flood_node/`, copy `secrets.example.h` to `secrets.h` and fill in:
   - the Wi-Fi name and password (2.4 GHz, WPA2 with a plain password; campus networks that need a student login or a web login page do not work, a phone hotspot does)
   - `MQTT_HOST` and `MQTT_PASS`, using the values printed by `setup_vm.sh`
   - `NODE_ID`: `"upstream"` (our board). If you build a second board, flash it with `"downstream"` and set `TWIN_ENABLED=0` in `cloud/.env`, then run `docker compose up -d` so the virtual node steps aside
2. Edit `config.h`:
   - `SENSOR_HEIGHT_CM`, `LEVEL_WARN_CM`, `LEVEL_DANGER_CM`
   - `RAIN_WET_THRESHOLD`
   - the buzzer setting
3. Upload `flood_node.ino` to the board, then unplug and replug USB once (see the DHT22 note above). The Serial Monitor shows `[WiFi] OK ... RSSI`, `[MQTT] ... OK` and a `[PUB ok]` line every 5 seconds, and the node appears on the dashboard. Keep the RSSI above about −80 dBm.

### 5. Simulator (optional)

The simulator lets you test the cloud and the dashboard without hardware. With the virtual node running, simulate only the upstream board:

```bash
pip install -r simulator/requirements.txt
python simulator/sim_nodes.py --host <VM_IP> --password <NODE_MQTT_PASS> --nodes upstream   # the twin plays downstream
python simulator/sim_nodes.py --host <VM_IP> --password <...>   # both boards (set TWIN_ENABLED=0 first)
```

## Tests

```bash
pip install pytest mongomock flask paho-mqtt pymongo
pytest -q tests                 # 31 unit + integration tests (no broker or database needed)
python tests/e2e_local.py       # end-to-end with a real Mosquitto (needs mosquitto + mosquitto_passwd)
E2E_TWIN=1 python tests/e2e_local.py   # same, with the virtual node playing downstream
```

The end-to-end test checks:

- both nodes come online
- a dashboard command reaches the node and changes the gate
- the ACL blocks a node from reading telemetry
- a wrong password is rejected
- the upstream node reaches DANGER
- the downstream node is warned while its own level is still below the warning threshold
- alerts do not flap
- history is stored
- with `E2E_TWIN=1`: the virtual downstream follows the upstream with the set flow delay (measured 30.9 s for a 30 s setting) and is marked as virtual

## Dependencies

| Where | Dependency | Version |
|---|---|---|
| Firmware | ESP8266 Arduino core | 3.1.2 |
| | PubSubClient | 2.8.0 |
| | ArduinoJson | 7.4.x |
| | DHT sensor library + Adafruit Unified Sensor | 1.4.x / 1.1.x |
| | Servo (bundled with the ESP8266 core) | — |
| Cloud | Docker Engine + Compose plugin | 24+ |
| | eclipse-mosquitto | 2.0.18 |
| | mongo | 7 |
| | Python | 3.12 (containers) |
| | paho-mqtt / pymongo / Flask / Gunicorn | 2.2.0 / 4.20.2 / 3.1.3 / 27.0.1 |
| Dashboard | Chart.js (bundled in `cloud/web/static/vendor`, MIT licence) | 4.6.2 |
| Tests | pytest, mongomock, Mosquitto 2.0 | — |

## Configuration reference

| File | Setting | Meaning |
|---|---|---|
| `config.h` | `SENSOR_HEIGHT_CM` | sensor face to the bottom of the empty channel |
| | `LEVEL_WARN_CM`, `LEVEL_DANGER_CM`, `HYSTERESIS_CM` | local alarm thresholds |
| | `RAIN_WET_THRESHOLD` | raw A0 value below which it counts as raining (850 on our board) |
| | `BUZZER_ACTIVE_LOW`, `BUZZER_USE_TONE` | buzzer module type |
| | `PUBLISH_INTERVAL_MS` | telemetry period (default 5000) |
| `cloud/.env` | `NODE_MQTT_PASS`, `CLOUD_MQTT_PASS` | broker passwords (generated by `setup_vm.sh`) |
| | `DASHBOARD_PASSWORD` | turns on dashboard login |
| | `NODE_LINKS` | water flow between nodes, e.g. `"upstream>downstream"` |
| | `TWIN_ENABLED` | 1 = the cloud plays the downstream point (default), 0 = off (a real second board) |
| | `TWIN_LAG_S`, `TWIN_GAIN` | flow delay in seconds (90) and downstream/upstream level ratio (0.9) |
| twin env | `TWIN_SOURCE`, `TWIN_NODE`, `TWIN_NAME`, `TWIN_BASE_CM` | which node to follow, which to publish as, its display name, base level (1 cm) |
| | `MONGO_URI` | use an external MongoDB such as Atlas |
| ingestor env | `TREND_WINDOW_S`, `RISK_HOLD_S` | trend window (180 s) and minimum alert hold time (20 s) |

## Troubleshooting

| Symptom | Fix |
|---|---|
| No COM port | Use a USB data cable and install the CH340 driver. |
| `distance= NO ECHO` on every line | Check Trig → D5 and Echo → D6. The RCWL-9610A board on 3V needs no divider; a classic HC-SR04 needs VU (5 V) plus the divider. |
| Echo line (D6) reads HIGH all the time | The Echo or D6 wire touches 3V: same breadboard row, or one pin off on the sensor header. Wire the sensor straight to the NodeMCU. |
| Some `NO ECHO` lines | Normal when the sensor points into an open room; the firmware uses the median of 5 pings. |
| `DHT22=NO DATA` or `temp_c: null` right after an upload | Unplug and replug USB (the DHT22 locks up when D4 toggles during flashing). |
| Wi-Fi drops, RSSI below −80 dBm | Move closer to the access point, or use a phone hotspot next to the board. |
| `[MQTT] failed (rc=-2)` | Wrong `MQTT_HOST`, or port 1883 is not open in the GCP firewall. |
| `[MQTT] failed (rc=5)` | Wrong MQTT username or password. |
| Node shows OFFLINE | Check that it is powered and on Wi-Fi. The dashboard marks a node offline after 30 s without data. |
| Buzzer always on / never on | Swap `BUZZER_ACTIVE_LOW` (run `hardware_test` first). |
| Board resets when the servo moves | Power from a good USB port or a 5 V supply; a 100–470 µF capacitor across the servo power helps. |

## Security notes and limitations

- MQTT runs on port 1883 with passwords and an ACL. For a real deployment, use TLS on port 8883 with an ESP32-class node, rotate the passwords, and put the dashboard behind HTTPS (for example a reverse proxy with Let's Encrypt).
- MongoDB is reachable only on the internal Docker network.
- The HC-SR04 is a prototype sensor. A field unit would use a waterproof ultrasonic sensor (such as the JSN-SR04T) in an IP65 enclosure, powered by solar.
- The thresholds are for a tabletop container. In a real drain they come from the drain depth and historical flood data.

## Team

| Name | Matric no. |
|---|---|
| | |
| | |
| | |

Demo video: <YouTube link>
