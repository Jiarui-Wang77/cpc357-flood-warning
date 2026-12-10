#pragma once
// =====================================================================
//  FloodWatch node - hardware configuration
//  Board: NodeMCU 1.0 (ESP-12E, ESP8266)
//  Change the numbers in this file to match YOUR wiring and container.
// =====================================================================

// ---------- Pin map (NodeMCU silk-screen labels) ----------
// Boot-safe pins only: D3 (GPIO0) and D4 (GPIO2) must be HIGH at boot and
// D8 (GPIO15) must be LOW at boot, so only parts that respect that go there.
#define PIN_TRIG        D5   // HC-SR04 TRIG
#define PIN_ECHO        D6   // HC-SR04 ECHO: direct for the 3.3 V RCWL-9610A board,
                                    // 1k / 2k divider for a classic 5 V-only HC-SR04
#define PIN_DHT         D4   // DHT22 DATA    (module has its own pull-up, idles HIGH).
                                    // D4 flickers while flashing: replug USB after an upload
                                    // if the DHT22 stops answering.
#define PIN_RAIN_AO     A0   // Rain module AO (the only analog pin on ESP8266)
#define PIN_SERVO       D1   // SG90 signal (orange wire)
#define PIN_BUZZER      D2   // Buzzer module I/O
#define PIN_LED_GREEN   D0
#define PIN_LED_YELLOW  D7
#define PIN_LED_RED     D8   // LED + resistor to GND keeps GPIO15 LOW at boot

// ---------- Buzzer module type (check with hardware_test first) ----------
#define BUZZER_ACTIVE_LOW  1   // 1 = beeps when I/O is LOW (most blue 3-pin modules), 0 = beeps when HIGH
#define BUZZER_USE_TONE    0   // 1 = passive buzzer (needs a tone signal), 0 = active buzzer

// ---------- Measurement geometry (centimetres) ----------
// Mount the HC-SR04 above the drain / container, pointing straight down.
// SENSOR_HEIGHT_CM = distance from the sensor face to the bottom when it is empty.
#define SENSOR_HEIGHT_CM   30.0f
#define LEVEL_WARN_CM      10.0f   // water level that turns the node YELLOW
#define LEVEL_DANGER_CM    18.0f   // water level that turns the node RED and closes the gate
#define HYSTERESIS_CM       1.0f   // must drop this far below a threshold before stepping down
#define MIN_VALID_CM        2.0f   // HC-SR04 blind zone
#define MAX_VALID_CM      400.0f

// ---------- Rain sensor ----------
// AO is high (~1024) when dry and drops when the plate is wet.
#define RAIN_WET_THRESHOLD  850    // raw A0 below this = raining. Our board: dry 1024,
                                   // a few drops 570-680 (calibrate with hardware_test)

// ---------- Gate (SG90 servo) ----------
#define GATE_OPEN_DEG     0
#define GATE_CLOSED_DEG  90

// ---------- Timing ----------
#define SENSE_INTERVAL_MS     1000UL   // read the ultrasonic + rain sensor
#define DHT_INTERVAL_MS       2500UL   // DHT22 needs >= 2 s between reads
#define PUBLISH_INTERVAL_MS   5000UL   // send telemetry to the cloud
#define MQTT_RETRY_MS         5000UL
#define DEFAULT_TEMP_C          28.0f  // used for sound-speed compensation until the DHT22 answers
