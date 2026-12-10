/*
  FloodWatch - hardware test (no Wi-Fi, no cloud)
  Run this BEFORE flood_node to check every part of the wiring and to calibrate.

  Board : NodeMCU 1.0 (ESP-12E Module)
  Serial: 115200 baud. Type  r  + Enter to repeat the output tests.

  What it does
    1. LEDs: green, yellow, red one after another
    2. Buzzer: three short tests, tells you which settings to put in config.h
    3. Servo: open (0 deg) -> closed (90 deg) -> open
    4. Then, every second: ultrasonic distance, rain sensor raw value, DHT22
*/

#include <DHT.h>
#include <Servo.h>

// Same pin map as flood_node/config.h
#define PIN_TRIG        D5
#define PIN_ECHO        D6
#define PIN_DHT         D4
#define PIN_RAIN_AO     A0
#define PIN_SERVO       D1
#define PIN_BUZZER      D2
#define PIN_LED_GREEN   D0
#define PIN_LED_YELLOW  D7
#define PIN_LED_RED     D8

DHT dht(PIN_DHT, DHT22);
Servo gateServo;

float pingCm() {
  digitalWrite(PIN_TRIG, LOW);
  delayMicroseconds(3);
  digitalWrite(PIN_TRIG, HIGH);
  delayMicroseconds(10);
  digitalWrite(PIN_TRIG, LOW);
  unsigned long us = pulseIn(PIN_ECHO, HIGH, 30000UL);
  if (us == 0) return NAN;
  return us * 0.0347f / 2.0f;   // speed of sound at ~28 C
}

void testLeds() {
  Serial.println(F("\n[1/3] LEDs: green -> yellow -> red"));
  const int pins[3] = {PIN_LED_GREEN, PIN_LED_YELLOW, PIN_LED_RED};
  const char* names[3] = {"green", "yellow", "red"};
  for (int i = 0; i < 3; i++) {
    Serial.printf("      %s on\n", names[i]);
    digitalWrite(pins[i], HIGH);
    delay(700);
    digitalWrite(pins[i], LOW);
  }
}

void testBuzzer() {
  Serial.println(F("\n[2/3] Buzzer - listen carefully:"));
  pinMode(PIN_BUZZER, OUTPUT);

  Serial.println(F("      test A: I/O pin LOW for 1 s"));
  digitalWrite(PIN_BUZZER, LOW);  delay(1000);
  digitalWrite(PIN_BUZZER, HIGH); delay(600);

  Serial.println(F("      test B: I/O pin HIGH for 1 s"));
  digitalWrite(PIN_BUZZER, HIGH); delay(1000);
  digitalWrite(PIN_BUZZER, LOW);  delay(600);

  Serial.println(F("      test C: 2.4 kHz tone for 1 s"));
  tone(PIN_BUZZER, 2400);
  delay(1000);
  noTone(PIN_BUZZER);

  pinMode(PIN_BUZZER, INPUT);   // leave it quiet whatever the module type
  Serial.println(F("      Loud beep in A  -> config.h: BUZZER_ACTIVE_LOW 1, BUZZER_USE_TONE 0"));
  Serial.println(F("      Loud beep in B  -> config.h: BUZZER_ACTIVE_LOW 0, BUZZER_USE_TONE 0"));
  Serial.println(F("      Only C sounded  -> config.h: BUZZER_USE_TONE 1 (passive buzzer)"));
}

void testServo() {
  Serial.println(F("\n[3/3] Servo: open (0) -> closed (90) -> open (0)"));
  gateServo.write(0);  delay(800);
  gateServo.write(90); delay(1000);
  gateServo.write(0);  delay(800);
}

void runOutputTests() {
  testLeds();
  testBuzzer();
  testServo();
  Serial.println(F("\nLive readings (put your hand under the HC-SR04, wet the rain plate):"));
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println(F("\n=== FloodWatch hardware test ==="));
  pinMode(PIN_TRIG, OUTPUT);
  pinMode(PIN_ECHO, INPUT);
  pinMode(PIN_LED_GREEN, OUTPUT);
  pinMode(PIN_LED_YELLOW, OUTPUT);
  pinMode(PIN_LED_RED, OUTPUT);
  dht.begin();
  gateServo.attach(PIN_SERVO, 500, 2400);
  runOutputTests();
}

void loop() {
  if (Serial.available()) {
    char c = Serial.read();
    if (c == 'r' || c == 'R') runOutputTests();
  }

  float d = pingCm();
  int rain = analogRead(PIN_RAIN_AO);
  float t = dht.readTemperature();
  float h = dht.readHumidity();

  if (isnan(d)) Serial.print(F("distance=  NO ECHO  "));
  else          Serial.printf("distance=%6.1f cm  ", d);
  Serial.printf("rain_raw=%4d (%s)  ", rain, rain < 850 ? "WET" : "dry");
  if (isnan(t)) Serial.println(F("DHT22=NO DATA"));
  else          Serial.printf("T=%.1f C  H=%.0f %%\n", t, h);

  delay(1000);
}
