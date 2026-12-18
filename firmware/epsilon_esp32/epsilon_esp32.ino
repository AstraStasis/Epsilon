/*
 * Epsilon Phase 16 — ESP32 Desk Hardware Bridge Firmware
 * ======================================================
 * Connects directly to the PC over USB Serial (115200 baud, JSON-lines) —
 * zero Wi-Fi provisioning and immune to ISP client isolation.
 *
 * Enable only the peripherals you wire up by toggling the ENABLE_* flags below.
 *
 * Recommended Arduino Libraries (install via Arduino IDE Library Manager):
 *   - ArduinoJson (v7+)
 *   - Adafruit NeoPixel       (if ENABLE_NEOPIXEL)
 *   - IRremoteESP8266         (if ENABLE_IR)
 *   - ESP32Servo              (if ENABLE_SERVOS)
 *   - DHT sensor library      (if ENABLE_DHT)
 *   - Adafruit SSD1306        (if ENABLE_OLED)
 */

#include <Arduino.h>
#include <ArduinoJson.h>

// ---- Feature toggles (set to 1 for hardware you have wired) ----
#define ENABLE_NEOPIXEL 0
#define ENABLE_IR       0
#define ENABLE_SERVOS   0
#define ENABLE_DHT      0
#define ENABLE_PRESENCE 0
#define ENABLE_RELAYS   1
#define ENABLE_OLED     0

// ---- Default GPIO pin map (ESP32 DevKit v1) ----
static const uint8_t PIN_LED_STRIP   = 13;
static const uint16_t LED_COUNT      = 16;
static const uint8_t PIN_IR_TX       = 4;
static const uint8_t PIN_IR_RX       = 15;
static const uint8_t PIN_SERVO_PAN   = 18;
static const uint8_t PIN_SERVO_TILT  = 19;
static const uint8_t PIN_DHT         = 27;
static const uint8_t PIN_PRESENCE    = 33;  // LD2410 OUT or PIR OUT
static const uint8_t RELAY_PINS[4]   = {25, 26, 32, 14};
static const bool    RELAY_ACTIVE_LOW = true;

#if ENABLE_NEOPIXEL
  #include <Adafruit_NeoPixel.h>
  Adafruit_NeoPixel strip(LED_COUNT, PIN_LED_STRIP, NEO_GRB + NEO_KHZ800);
#endif

#if ENABLE_IR
  #include <IRremoteESP8266.h>
  #include <IRsend.h>
  #include <IRrecv.h>
  #include <IRutils.h>
  IRsend irsend(PIN_IR_TX);
  IRrecv irrecv(PIN_IR_RX, 1024, 50, true);
  decode_results irResults;
#endif

#if ENABLE_SERVOS
  #include <ESP32Servo.h>
  Servo servoPan;
  Servo servoTilt;
#endif

#if ENABLE_DHT
  #include <DHT.h>
  DHT dht(PIN_DHT, DHT22);
#endif

#if ENABLE_OLED
  #include <Wire.h>
  #include <Adafruit_GFX.h>
  #include <Adafruit_SSD1306.h>
  Adafruit_SSD1306 display(128, 64, &Wire, -1);
#endif

static String rxLine;
static unsigned long lastEnvMs = 0;
static int lastPresence = -1;
static unsigned long irLearnUntilMs = 0;

static void sendAck(const char* cmd, bool ok, const char* note = "") {
  JsonDocument out;
  out["event"] = "ack";
  out["cmd"] = cmd;
  out["ok"] = ok;
  if (note && note[0]) out["note"] = note;
  serializeJson(out, Serial);
  Serial.println();
}

static void applyLed(const char* state, float volume) {
#if ENABLE_NEOPIXEL
  uint8_t r = 10, g = 24, b = 48;  // standby deep blue
  float bright = 0.25f + 0.75f * constrain(volume, 0.0f, 1.0f);
  if (strcmp(state, "listening") == 0)      { r = 56;  g = 189; b = 248; }
  else if (strcmp(state, "thinking") == 0)  { r = 129; g = 140; b = 248; }
  else if (strcmp(state, "speaking") == 0)  { r = 34;  g = 211; b = 238; }
  else if (strcmp(state, "alert") == 0)     { r = 248; g = 113; b = 113; }
  else if (strcmp(state, "sentry") == 0)    { r = 251; g = 146; b = 60;  }
  else if (strcmp(state, "off") == 0 || strcmp(state, "muted") == 0) { r = g = b = 0; }
  uint32_t color = strip.Color((uint8_t)(r * bright), (uint8_t)(g * bright), (uint8_t)(b * bright));
  for (uint16_t i = 0; i < LED_COUNT; i++) strip.setPixelColor(i, color);
  strip.show();
#else
  (void)state; (void)volume;
#endif
}

static void applyOled(const char* state, const char* line1, const char* line2) {
#if ENABLE_OLED
  display.clearDisplay();
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(0, 0);
  display.print("EPSILON  [");
  display.print(state);
  display.println("]");
  display.drawFastHLine(0, 11, 128, SSD1306_WHITE);
  display.setCursor(0, 18);
  display.println(line1);
  display.setCursor(0, 38);
  display.println(line2);
  display.display();
#else
  (void)state; (void)line1; (void)line2;
#endif
}

static void handleCommand(const String& line) {
  JsonDocument doc;
  if (deserializeJson(doc, line)) return;
  const char* cmd = doc["cmd"] | "";

  if (strcmp(cmd, "ping") == 0) {
    JsonDocument out;
    out["event"] = "pong";
    out["fw"] = "epsilon-esp32-1.0";
    serializeJson(out, Serial);
    Serial.println();
    return;
  }

  if (strcmp(cmd, "led") == 0) {
    applyLed(doc["state"] | "standby", doc["volume"] | 0.0f);
    return;
  }

  if (strcmp(cmd, "oled") == 0) {
    applyOled(doc["state"] | "", doc["line1"] | "", doc["line2"] | "");
    return;
  }

  if (strcmp(cmd, "servo") == 0) {
#if ENABLE_SERVOS
    int pan  = constrain((int)(doc["pan"]  | 90), 0, 180);
    int tilt = constrain((int)(doc["tilt"] | 90), 0, 180);
    servoPan.write(pan);
    servoTilt.write(tilt);
    sendAck("servo", true);
#else
    sendAck("servo", false, "servos_disabled");
#endif
    return;
  }

  if (strcmp(cmd, "relay") == 0) {
#if ENABLE_RELAYS
    int ch = doc["channel"] | 0;
    bool on = doc["on"] | false;
    if (ch >= 1 && ch <= 4) {
      uint8_t pin = RELAY_PINS[ch - 1];
      digitalWrite(pin, RELAY_ACTIVE_LOW ? (on ? LOW : HIGH) : (on ? HIGH : LOW));
      sendAck("relay", true);
    } else {
      sendAck("relay", false, "invalid_channel");
    }
#else
    sendAck("relay", false, "relays_disabled");
#endif
    return;
  }

  if (strcmp(cmd, "ir_learn") == 0) {
#if ENABLE_IR
    unsigned long timeoutMs = doc["timeout_ms"] | 8000UL;
    irLearnUntilMs = millis() + timeoutMs;
    irrecv.resume();
    sendAck("ir_learn", true);
#else
    sendAck("ir_learn", false, "ir_disabled");
#endif
    return;
  }

  if (strcmp(cmd, "ir_send") == 0) {
#if ENABLE_IR
    const char* codeStr = doc["code"] | "0x0";
    uint16_t bits = doc["bits"] | 32;
    uint64_t val = strtoull(codeStr, nullptr, 16);
    irsend.sendNEC(val, bits);
    sendAck("ir_send", true);
#else
    sendAck("ir_send", false, "ir_disabled");
#endif
    return;
  }
}

void setup() {
  Serial.begin(115200);
  rxLine.reserve(256);

#if ENABLE_RELAYS
  for (uint8_t i = 0; i < 4; i++) {
    pinMode(RELAY_PINS[i], OUTPUT);
    digitalWrite(RELAY_PINS[i], RELAY_ACTIVE_LOW ? HIGH : LOW);
  }
#endif

#if ENABLE_NEOPIXEL
  strip.begin();
  strip.show();
#endif

#if ENABLE_IR
  irsend.begin();
  irrecv.enableIRIn();
#endif

#if ENABLE_SERVOS
  servoPan.attach(PIN_SERVO_PAN);
  servoTilt.attach(PIN_SERVO_TILT);
  servoPan.write(90);
  servoTilt.write(90);
#endif

#if ENABLE_DHT
  dht.begin();
#endif

#if ENABLE_PRESENCE
  pinMode(PIN_PRESENCE, INPUT);
#endif

#if ENABLE_OLED
  if (display.begin(SSD1306_SWITCHCAPVCC, 0x3C)) {
    applyOled("ready", "USB Bridge Online", "115200 baud");
  }
#endif
}

void loop() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n') {
      if (rxLine.length() > 0) handleCommand(rxLine);
      rxLine = "";
    } else if (c != '\r' && rxLine.length() < 512) {
      rxLine += c;
    }
  }

#if ENABLE_IR
  if (irLearnUntilMs > 0) {
    if (millis() > irLearnUntilMs) {
      irLearnUntilMs = 0;
    } else if (irrecv.decode(&irResults)) {
      if (irResults.value != 0 && irResults.value != UINT64_MAX) {
        char hexBuf[24];
        snprintf(hexBuf, sizeof(hexBuf), "0x%llX", (unsigned long long)irResults.value);
        JsonDocument out;
        out["event"] = "ir_learned";
        out["protocol"] = typeToString(irResults.decode_type);
        out["code"] = hexBuf;
        out["bits"] = irResults.bits;
        serializeJson(out, Serial);
        Serial.println();
        irLearnUntilMs = 0;
      }
      irrecv.resume();
    }
  }
#endif

#if ENABLE_PRESENCE
  int cur = digitalRead(PIN_PRESENCE);
  if (cur != lastPresence) {
    lastPresence = cur;
    JsonDocument out;
    out["event"] = "presence";
    out["present"] = (cur == HIGH);
    serializeJson(out, Serial);
    Serial.println();
  }
#endif

#if ENABLE_DHT
  if (millis() - lastEnvMs >= 15000UL) {
    lastEnvMs = millis();
    float t = dht.readTemperature();
    float h = dht.readHumidity();
    if (!isnan(t) && !isnan(h)) {
      JsonDocument out;
      out["event"] = "env";
      out["temp_c"] = t;
      out["humidity"] = h;
      serializeJson(out, Serial);
      Serial.println();
    }
  }
#endif
}
