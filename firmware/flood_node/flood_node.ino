/*
  FloodWatch - IoT flash-flood early-warning node
  CPC357 IoT Architecture & Smart Applications project (UN SDG 11.5)

  Board    : NodeMCU 1.0 (ESP-12E Module), ESP8266 Arduino core 3.1.x
  Sensors  : HC-SR04 ultrasonic (water level), rain module AO (rain intensity),
             DHT22 (temperature / humidity, also used for sound-speed compensation)
  Outputs  : green / yellow / red LEDs, buzzer, SG90 servo "flood gate"
  Uplink   : MQTT over Wi-Fi to Mosquitto on a cloud VM

  Topics (NODE_ID = "upstream" or "downstream"):
    flood/<NODE_ID>/telemetry  node -> cloud  JSON reading every PUBLISH_INTERVAL_MS
    flood/<NODE_ID>/status     node -> cloud  retained online flag (Last Will = offline)
    flood/<NODE_ID>/cmd        cloud -> node  {"cmd":"mute","minutes":5} | {"cmd":"unmute"}
                                              {"cmd":"gate","value":"open|close|auto"} | {"cmd":"test"}

  The alarm logic runs on the node itself (edge computing): LEDs, buzzer and gate
  keep working when Wi-Fi or the cloud is down. The cloud adds history, rate-of-rise
  analytics, upstream/downstream prediction and the dashboard.

  Libraries (Arduino Library Manager): PubSubClient (Nick O'Leary), ArduinoJson 7.x
  (Benoit Blanchon), DHT sensor library + Adafruit Unified Sensor (Adafruit).
  Servo is part of the ESP8266 core.
*/

#include <ESP8266WiFi.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <DHT.h>
#include <Servo.h>

#include "config.h"
#include "secrets.h"   // copy secrets.example.h -> secrets.h and fill it in

#define FW_VERSION "1.0.0"

// ---------------------------------------------------------------------------
// Types and globals
// ---------------------------------------------------------------------------
enum AlertState : uint8_t { STATE_NORMAL = 0, STATE_WARNING = 1, STATE_DANGER = 2 };
const char* const STATE_NAMES[] = {"NORMAL", "WARNING", "DANGER"};

enum GateMode : uint8_t { GATE_AUTO = 0, GATE_FORCE_OPEN = 1, GATE_FORCE_CLOSED = 2 };
const char* const GATE_MODE_NAMES[] = {"auto", "open", "closed"};

WiFiClient   wifiClient;
PubSubClient mqtt(wifiClient);
DHT          dht(PIN_DHT, DHT22);
Servo        gateServo;

char topicTelemetry[64];
char topicStatus[64];
char topicCmd[64];

// Latest sensor values (NAN = no valid reading yet)
float distanceCm = NAN;
float levelCm    = NAN;
float tempC      = NAN;
float humPct     = NAN;
int   rainRaw    = 1024;
bool  raining    = false;
int   echoFailures = 0;

// Local decision state
AlertState    state       = STATE_NORMAL;
GateMode      gateMode    = GATE_AUTO;
bool          gateClosed  = false;
bool          buzzerOn    = false;
unsigned long mutedUntil  = 0;   // millis() deadline, 0 = not muted
unsigned long testUntil   = 0;   // millis() deadline for the "test" beep
unsigned long seq         = 0;

unsigned long lastSense = 0, lastDht = 0, lastPublish = 0, lastLog = 0, lastMqttTry = 0;
bool publishNow = false;

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------
float round1(float v) { return roundf(v * 10.0f) / 10.0f; }

bool deadlineActive(unsigned long deadline) {
  return deadline != 0 && (long)(millis() - deadline) < 0;
}

unsigned long deadlineFromNow(unsigned long ms) {
  unsigned long d = millis() + ms;
  return d == 0 ? 1 : d;   // 0 means "off"
}

int rainPercent() {
  int p = (1023 - rainRaw) * 100 / 1023;
  return constrain(p, 0, 100);
}

// ---------------------------------------------------------------------------
// Sensors
// ---------------------------------------------------------------------------
float pingOnceCm(float cmPerMicrosecond) {
  digitalWrite(PIN_TRIG, LOW);
  delayMicroseconds(3);
  digitalWrite(PIN_TRIG, HIGH);
  delayMicroseconds(10);
  digitalWrite(PIN_TRIG, LOW);
  unsigned long echoUs = pulseIn(PIN_ECHO, HIGH, 30000UL);   // 30 ms ~ 5 m round trip
  if (echoUs == 0) return NAN;
  return echoUs * cmPerMicrosecond / 2.0f;
}

// Median of 5 pings rejects the odd spike from ripples or a bad echo.
// Speed of sound is corrected with the DHT22 temperature: v = 331.3 + 0.606 * T (m/s).
float readDistanceCm() {
  float t = isnan(tempC) ? DEFAULT_TEMP_C : tempC;
  float cmPerUs = (331.3f + 0.606f * t) / 10000.0f;
  float samples[5];
  int n = 0;
  for (int i = 0; i < 5; i++) {
    float d = pingOnceCm(cmPerUs);
    if (!isnan(d) && d >= MIN_VALID_CM && d <= MAX_VALID_CM) samples[n++] = d;
    delay(15);
  }
  if (n < 3) return NAN;
  for (int i = 1; i < n; i++) {               // insertion sort, n <= 5
    float key = samples[i];
    int j = i - 1;
    while (j >= 0 && samples[j] > key) { samples[j + 1] = samples[j]; j--; }
    samples[j + 1] = key;
  }
  return samples[n / 2];
}

void senseWater() {
  float d = readDistanceCm();
  if (isnan(d)) {
    if (++echoFailures == 3) Serial.println(F("[HC-SR04] no echo: check TRIG/ECHO wiring, and aim at a flat surface within ~1 m"));
    return;   // keep the last good value
  }
  echoFailures = 0;
  distanceCm = d;
  float level = SENSOR_HEIGHT_CM - d;
  levelCm = level < 0 ? 0 : level;
}

void senseRain() {
  long sum = 0;
  for (int i = 0; i < 4; i++) { sum += analogRead(PIN_RAIN_AO); delay(3); }
  rainRaw = sum / 4;
  raining = rainRaw < RAIN_WET_THRESHOLD;
}

void senseClimate() {
  float t = dht.readTemperature();
  float h = dht.readHumidity();
  static uint8_t dhtFailures = 0;
  if (!isnan(t) && !isnan(h)) { tempC = t; humPct = h; dhtFailures = 0; return; }
  // D4 toggles while the board is being flashed, which can lock the DHT22 up until its power is cycled
  if (++dhtFailures == 4) Serial.println(F("[DHT22] no data: check the wiring, or unplug and replug USB after an upload"));
}

// ---------------------------------------------------------------------------
// Edge decision logic (three levels with hysteresis so it does not flicker)
// ---------------------------------------------------------------------------
void evaluateState() {
  if (isnan(levelCm)) return;
  AlertState next = state;
  switch (state) {
    case STATE_NORMAL:
      if (levelCm >= LEVEL_DANGER_CM)      next = STATE_DANGER;
      else if (levelCm >= LEVEL_WARN_CM)   next = STATE_WARNING;
      break;
    case STATE_WARNING:
      if (levelCm >= LEVEL_DANGER_CM)                    next = STATE_DANGER;
      else if (levelCm < LEVEL_WARN_CM - HYSTERESIS_CM)  next = STATE_NORMAL;
      break;
    case STATE_DANGER:
      if (levelCm < LEVEL_DANGER_CM - HYSTERESIS_CM)
        next = (levelCm >= LEVEL_WARN_CM - HYSTERESIS_CM) ? STATE_WARNING : STATE_NORMAL;
      break;
  }
  if (next != state) {
    Serial.printf("[STATE] %s -> %s (level %.1f cm)\n", STATE_NAMES[state], STATE_NAMES[next], levelCm);
    state = next;
    publishNow = true;
  }
}

// ---------------------------------------------------------------------------
// Actuators
// ---------------------------------------------------------------------------
void buzzerWrite(bool on) {
#if BUZZER_USE_TONE
  if (on) { tone(PIN_BUZZER, 2400); return; }
  noTone(PIN_BUZZER);
#endif
  // active-low module: on -> LOW, off -> HIGH; active-high module: the opposite
  digitalWrite(PIN_BUZZER, (on != (bool)BUZZER_ACTIVE_LOW) ? HIGH : LOW);
}

void setBuzzer(bool on) {
  if (on == buzzerOn) return;
  buzzerOn = on;
  buzzerWrite(on);
}

void updateBuzzer() {
  unsigned long t = millis();
  bool on = false;
  if (deadlineActive(testUntil)) {
    on = true;
  } else if (!deadlineActive(mutedUntil)) {
    if (state == STATE_DANGER)       on = (t % 600) < 300;    // fast beeping
    else if (state == STATE_WARNING) on = (t % 5000) < 150;   // short chirp every 5 s
  }
  setBuzzer(on);
}

void updateLeds() {
  bool linkUp = mqtt.connected();
  bool blink  = (millis() % 1000) < 500;
  // Green blinks while the node is NORMAL but not connected to the cloud
  digitalWrite(PIN_LED_GREEN,  (state == STATE_NORMAL && (linkUp || blink)) ? HIGH : LOW);
  digitalWrite(PIN_LED_YELLOW, state == STATE_WARNING ? HIGH : LOW);
  digitalWrite(PIN_LED_RED,    state == STATE_DANGER  ? HIGH : LOW);
}

void applyGate() {
  bool shouldClose;
  if (gateMode == GATE_FORCE_OPEN)        shouldClose = false;
  else if (gateMode == GATE_FORCE_CLOSED) shouldClose = true;
  else                                    shouldClose = (state == STATE_DANGER);
  if (shouldClose == gateClosed) return;
  gateClosed = shouldClose;
  gateServo.write(gateClosed ? GATE_CLOSED_DEG : GATE_OPEN_DEG);
  Serial.printf("[GATE] %s (mode %s)\n", gateClosed ? "CLOSED" : "OPEN", GATE_MODE_NAMES[gateMode]);
  publishNow = true;
}

// ---------------------------------------------------------------------------
// MQTT
// ---------------------------------------------------------------------------
void onCommand(char* topic, byte* payload, unsigned int length) {
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, (const char*)payload, length);
  if (err) { Serial.printf("[CMD] bad JSON: %s\n", err.c_str()); return; }

  const char* cmd = doc["cmd"] | "";
  Serial.printf("[CMD] %s\n", cmd);

  if (strcmp(cmd, "mute") == 0) {
    int minutes = doc["minutes"] | 5;
    minutes = constrain(minutes, 1, 120);
    mutedUntil = deadlineFromNow((unsigned long)minutes * 60000UL);
  } else if (strcmp(cmd, "unmute") == 0) {
    mutedUntil = 0;
  } else if (strcmp(cmd, "gate") == 0) {
    const char* v = doc["value"] | "auto";
    if (strcmp(v, "open") == 0)                               gateMode = GATE_FORCE_OPEN;
    else if (strcmp(v, "close") == 0 || strcmp(v, "closed") == 0) gateMode = GATE_FORCE_CLOSED;
    else                                                      gateMode = GATE_AUTO;
  } else if (strcmp(cmd, "test") == 0) {
    testUntil = deadlineFromNow(1000UL);
  } else {
    Serial.println(F("[CMD] unknown command ignored"));
    return;
  }
  publishNow = true;   // report the new state straight away
}

void publishStatus() {
  JsonDocument doc;
  doc["node"]   = NODE_ID;
  doc["name"]   = NODE_NAME;
  doc["online"] = true;
  doc["ip"]     = WiFi.localIP().toString();
  doc["fw"]     = FW_VERSION;
  char buf[200];
  size_t n = serializeJson(doc, buf, sizeof(buf));
  mqtt.publish(topicStatus, (const uint8_t*)buf, n, true);   // retained
}

bool mqttConnect() {
  char clientId[48];
  snprintf(clientId, sizeof(clientId), "flood-%s-%06X", NODE_ID, (unsigned)ESP.getChipId());
  char will[96];
  snprintf(will, sizeof(will), "{\"node\":\"%s\",\"online\":false}", NODE_ID);

  Serial.printf("[MQTT] connecting to %s:%d as %s ... ", MQTT_HOST, MQTT_PORT, clientId);
  if (!mqtt.connect(clientId, MQTT_USER, MQTT_PASS, topicStatus, 1, true, will)) {
    Serial.printf("failed (rc=%d)\n", mqtt.state());
    return false;
  }
  Serial.println(F("OK"));
  publishStatus();
  mqtt.subscribe(topicCmd, 1);
  publishNow = true;
  return true;
}

void buildTelemetry(JsonDocument& doc) {
  doc["node"]     = NODE_ID;
  doc["name"]     = NODE_NAME;
  doc["seq"]      = ++seq;
  doc["uptime_s"] = millis() / 1000;
  if (isnan(levelCm)) {
    doc["distance_cm"] = nullptr;
    doc["level_cm"]    = nullptr;
    doc["level_pct"]   = nullptr;
  } else {
    doc["distance_cm"] = round1(distanceCm);
    doc["level_cm"]    = round1(levelCm);
    doc["level_pct"]   = round1(levelCm * 100.0f / SENSOR_HEIGHT_CM);
  }
  doc["rain_raw"] = rainRaw;
  doc["rain_pct"] = rainPercent();
  doc["raining"]  = raining;
  if (isnan(tempC)) { doc["temp_c"] = nullptr; doc["hum_pct"] = nullptr; }
  else              { doc["temp_c"] = round1(tempC); doc["hum_pct"] = round1(humPct); }
  doc["state"]     = STATE_NAMES[state];
  doc["gate"]      = gateClosed ? "closed" : "open";
  doc["gate_mode"] = GATE_MODE_NAMES[gateMode];
  doc["muted"]     = deadlineActive(mutedUntil);
  doc["rssi"]      = WiFi.RSSI();
  JsonObject cfg = doc["cfg"].to<JsonObject>();
  cfg["height_cm"] = SENSOR_HEIGHT_CM;
  cfg["warn_cm"]   = LEVEL_WARN_CM;
  cfg["danger_cm"] = LEVEL_DANGER_CM;
}

void publishTelemetry() {
  JsonDocument doc;
  buildTelemetry(doc);
  char buf[512];
  size_t n = serializeJson(doc, buf, sizeof(buf));
  bool ok = mqtt.publish(topicTelemetry, (const uint8_t*)buf, n, false);
  Serial.printf("[PUB %s] %s\n", ok ? "ok" : "FAIL", buf);
}

void logLocal() {
  Serial.printf("[LOCAL] level=%.1fcm dist=%.1fcm rain=%d%% T=%.1fC H=%.0f%% state=%s gate=%s wifi=%s mqtt=%s\n",
                levelCm, distanceCm, rainPercent(), tempC, humPct, STATE_NAMES[state],
                gateClosed ? "closed" : "open",
                WiFi.status() == WL_CONNECTED ? "up" : "down",
                mqtt.connected() ? "up" : "down");
}

// ---------------------------------------------------------------------------
// Setup / loop
// ---------------------------------------------------------------------------
void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println();
  Serial.printf("=== FloodWatch node \"%s\" fw %s ===\n", NODE_ID, FW_VERSION);

  pinMode(PIN_TRIG, OUTPUT);
  pinMode(PIN_ECHO, INPUT);
  pinMode(PIN_LED_GREEN, OUTPUT);
  pinMode(PIN_LED_YELLOW, OUTPUT);
  pinMode(PIN_LED_RED, OUTPUT);
  pinMode(PIN_BUZZER, OUTPUT);
  buzzerWrite(false);

  dht.begin();
  gateServo.attach(PIN_SERVO, 500, 2400);
  gateServo.write(GATE_OPEN_DEG);

  snprintf(topicTelemetry, sizeof(topicTelemetry), "flood/%s/telemetry", NODE_ID);
  snprintf(topicStatus,    sizeof(topicStatus),    "flood/%s/status",    NODE_ID);
  snprintf(topicCmd,       sizeof(topicCmd),       "flood/%s/cmd",       NODE_ID);

  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.printf("[WiFi] connecting to \"%s\"", WIFI_SSID);
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < 10000UL) { delay(250); Serial.print('.'); }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED)
    Serial.printf("[WiFi] OK  IP=%s  RSSI=%d dBm\n", WiFi.localIP().toString().c_str(), (int)WiFi.RSSI());
  else
    Serial.println(F("[WiFi] not connected yet - running offline, will keep retrying"));

  wifiClient.setTimeout(2000);        // keep a dead broker from freezing the alarm logic
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setCallback(onCommand);
  mqtt.setBufferSize(768);
  mqtt.setKeepAlive(15);
  mqtt.setSocketTimeout(3);
}

void loop() {
  unsigned long now = millis();

  // 1. Network housekeeping (never blocks for long)
  if (WiFi.status() == WL_CONNECTED) {
    if (!mqtt.connected() && now - lastMqttTry >= MQTT_RETRY_MS) {
      lastMqttTry = now;
      mqttConnect();
    }
    mqtt.loop();
  }

  // 2. Sensing
  if (now - lastDht >= DHT_INTERVAL_MS) { lastDht = now; senseClimate(); }
  if (now - lastSense >= SENSE_INTERVAL_MS) {
    lastSense = now;
    senseWater();
    senseRain();
    evaluateState();
  }

  // 3. Local actuation (works with or without the cloud)
  applyGate();
  updateLeds();
  updateBuzzer();

  // 4. Uplink and serial log
  if (publishNow || now - lastPublish >= PUBLISH_INTERVAL_MS) {
    lastPublish = now;
    bool wasForced = publishNow;
    publishNow = false;
    if (mqtt.connected()) publishTelemetry();
    else if (!wasForced) logLocal();
  }
}
