#pragma once
// =====================================================================
//  Copy this file to "secrets.h" in the same folder and fill it in.
//  secrets.h is listed in .gitignore so your passwords never reach GitHub.
// =====================================================================

// Phone hotspot or home Wi-Fi. ESP8266 supports 2.4 GHz only.
#define WIFI_SSID   "YOUR_WIFI_NAME"
#define WIFI_PASS   "YOUR_WIFI_PASSWORD"

// The cloud VM running Mosquitto (external IP of the GCP VM)
#define MQTT_HOST   "YOUR_VM_EXTERNAL_IP"
#define MQTT_PORT   1883
#define MQTT_USER   "floodnode"
#define MQTT_PASS   "CHANGE_ME"

// One board = one monitoring point. Flash board 1 with "upstream"
// and board 2 with "downstream".
#define NODE_ID     "upstream"
#define NODE_NAME   "Upstream drain"
