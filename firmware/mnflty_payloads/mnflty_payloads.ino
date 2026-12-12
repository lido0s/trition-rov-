// MNFLTY Payload Controller (R25)
// Supports 4 payloads:
//   1 = GRIPPER_1 (dual-pin actuator / driver)
//   2 = GRIPPER_2 (dual-pin actuator / driver)
//   3 = PUMP_1    (PWM + direction / relay)
//   4 = PUMP_2    (PWM + direction / relay)
//
// Actions:
//   0 = HEARTBEAT
//   1 = STOP
//   2 = OPEN_OR_FWD
//   3 = CLOSE_OR_REV
//   4 = SET_VALUE (0..255)
//
// Wire framing:
//   Request : MSG <seq> <payload_id> <action_id> <value>
//   Success : OK <seq> <payload_id> <action_id> <value>
//   Error   : ERR <seq> <error_code> <message>

#include <Arduino.h>

static const long SERIAL_BAUD = 115200;
static const size_t LINE_BUF_SIZE = 128;
static const unsigned long HEARTBEAT_TIMEOUT_MS = 3000UL;

// Adjust pins to match your bottomside hardware wiring
static const uint8_t PIN_GRIP1_OPEN  = 4;
static const uint8_t PIN_GRIP1_CLOSE = 5;
static const uint8_t PIN_GRIP2_OPEN  = 6;
static const uint8_t PIN_GRIP2_CLOSE = 7;

static const uint8_t PIN_PUMP1_PWM   = 9;
static const uint8_t PIN_PUMP1_DIR   = 8;
static const uint8_t PIN_PUMP2_PWM   = 10;
static const uint8_t PIN_PUMP2_DIR   = 11;

enum PayloadId : int {
  PAYLOAD_GRIPPER_1 = 1,
  PAYLOAD_GRIPPER_2 = 2,
  PAYLOAD_PUMP_1    = 3,
  PAYLOAD_PUMP_2    = 4
};

enum ActionId : int {
  ACTION_HEARTBEAT    = 0,
  ACTION_STOP         = 1,
  ACTION_OPEN_OR_FWD  = 2,
  ACTION_CLOSE_OR_REV = 3,
  ACTION_SET_VALUE    = 4
};

enum ErrorCode : int {
  ERR_UNKNOWN_PAYLOAD = 1,
  ERR_UNKNOWN_ACTION  = 2,
  ERR_OUT_OF_RANGE    = 3,
  ERR_SERIAL_FAULT    = 4,
  ERR_MALFORMED_FRAME = 5
};

struct PayloadState {
  int value;
  int mode; // 0 = stop, 1 = open/fwd, 2 = close/rev
};

static PayloadState states[5];
static char lineBuf[LINE_BUF_SIZE];
static size_t lineLen = 0;
static unsigned long lastHeartbeatMs = 0;
static bool failsafeTriggered = false;

static void applyHardware(int payloadId) {
  PayloadState &st = states[payloadId];
  uint8_t mag = (uint8_t)constrain(st.value, 0, 255);

  if (payloadId == PAYLOAD_GRIPPER_1) {
    uint8_t pOpen = (st.mode == 1) ? mag : 0;
    uint8_t pClose = (st.mode == 2) ? mag : 0;
    digitalWrite(PIN_GRIP1_OPEN, pOpen > 0 ? HIGH : LOW);
    digitalWrite(PIN_GRIP1_CLOSE, pClose > 0 ? HIGH : LOW);
  } else if (payloadId == PAYLOAD_GRIPPER_2) {
    uint8_t pOpen = (st.mode == 1) ? mag : 0;
    uint8_t pClose = (st.mode == 2) ? mag : 0;
    digitalWrite(PIN_GRIP2_OPEN, pOpen > 0 ? HIGH : LOW);
    digitalWrite(PIN_GRIP2_CLOSE, pClose > 0 ? HIGH : LOW);
  } else if (payloadId == PAYLOAD_PUMP_1) {
    if (st.mode == 1) {
      digitalWrite(PIN_PUMP1_DIR, HIGH);
      analogWrite(PIN_PUMP1_PWM, mag);
    } else if (st.mode == 2) {
      digitalWrite(PIN_PUMP1_DIR, LOW);
      analogWrite(PIN_PUMP1_PWM, mag);
    } else {
      analogWrite(PIN_PUMP1_PWM, 0);
      digitalWrite(PIN_PUMP1_DIR, LOW);
    }
  } else if (payloadId == PAYLOAD_PUMP_2) {
    if (st.mode == 1) {
      digitalWrite(PIN_PUMP2_DIR, HIGH);
      analogWrite(PIN_PUMP2_PWM, mag);
    } else if (st.mode == 2) {
      digitalWrite(PIN_PUMP2_DIR, LOW);
      analogWrite(PIN_PUMP2_PWM, mag);
    } else {
      analogWrite(PIN_PUMP2_PWM, 0);
      digitalWrite(PIN_PUMP2_DIR, LOW);
    }
  }
}

static void stopAllPayloads() {
  for (int id = PAYLOAD_GRIPPER_1; id <= PAYLOAD_PUMP_2; ++id) {
    states[id].mode = 0;
    states[id].value = 0;
    applyHardware(id);
  }
}

static void sendOk(long seq, int payloadId, int actionId, int value) {
  Serial.print("OK ");
  Serial.print(seq);
  Serial.print(' ');
  Serial.print(payloadId);
  Serial.print(' ');
  Serial.print(actionId);
  Serial.print(' ');
  Serial.println(value);
}

static void sendErr(long seq, int errCode, const char *msg) {
  Serial.print("ERR ");
  Serial.print(seq);
  Serial.print(' ');
  Serial.print(errCode);
  Serial.print(' ');
  Serial.println(msg);
}

static void handleLine(char *line) {
  while (*line == ' ' || *line == '\t' || *line == '\r') {
    ++line;
  }
  size_t len = strlen(line);
  while (len > 0 && (line[len - 1] == ' ' || line[len - 1] == '\t' || line[len - 1] == '\r')) {
    line[--len] = '\0';
  }
  if (len == 0) {
    return;
  }

  char *tok0 = strtok(line, " \t");
  char *tok1 = strtok(nullptr, " \t");
  char *tok2 = strtok(nullptr, " \t");
  char *tok3 = strtok(nullptr, " \t");
  char *tok4 = strtok(nullptr, " \t");
  char *extra = strtok(nullptr, " \t");

  if (!tok0 || !tok1 || !tok2 || !tok3 || !tok4 || extra != nullptr || strcmp(tok0, "MSG") != 0) {
    sendErr(0, ERR_MALFORMED_FRAME, "expected MSG seq payload action value");
    return;
  }

  long seq = atol(tok1);
  int payloadId = atoi(tok2);
  int actionId = atoi(tok3);
  int value = atoi(tok4);

  if (seq < 0 || seq > 999999L || value < 0 || value > 255) {
    sendErr(seq < 0 ? 0 : seq, ERR_OUT_OF_RANGE, "seq or value out of range");
    return;
  }

  if (payloadId < PAYLOAD_GRIPPER_1 || payloadId > PAYLOAD_PUMP_2) {
    sendErr(seq, ERR_UNKNOWN_PAYLOAD, "unknown payload_id");
    return;
  }

  if (actionId < ACTION_HEARTBEAT || actionId > ACTION_SET_VALUE) {
    sendErr(seq, ERR_UNKNOWN_ACTION, "unknown action_id");
    return;
  }

  lastHeartbeatMs = millis();
  failsafeTriggered = false;

  PayloadState &st = states[payloadId];

  switch (actionId) {
    case ACTION_HEARTBEAT:
      sendOk(seq, payloadId, actionId, st.value);
      break;

    case ACTION_STOP:
      st.mode = 0;
      st.value = 0;
      applyHardware(payloadId);
      sendOk(seq, payloadId, actionId, 0);
      break;

    case ACTION_OPEN_OR_FWD:
      st.mode = 1;
      st.value = (value > 0) ? value : 255;
      applyHardware(payloadId);
      sendOk(seq, payloadId, actionId, st.value);
      break;

    case ACTION_CLOSE_OR_REV:
      st.mode = 2;
      st.value = (value > 0) ? value : 255;
      applyHardware(payloadId);
      sendOk(seq, payloadId, actionId, st.value);
      break;

    case ACTION_SET_VALUE:
      st.value = value;
      if (value == 0) {
        st.mode = 0;
      } else if (st.mode == 0) {
        st.mode = 1;
      }
      applyHardware(payloadId);
      sendOk(seq, payloadId, actionId, st.value);
      break;
  }
}

void setup() {
  pinMode(PIN_GRIP1_OPEN, OUTPUT);
  pinMode(PIN_GRIP1_CLOSE, OUTPUT);
  pinMode(PIN_GRIP2_OPEN, OUTPUT);
  pinMode(PIN_GRIP2_CLOSE, OUTPUT);
  pinMode(PIN_PUMP1_PWM, OUTPUT);
  pinMode(PIN_PUMP1_DIR, OUTPUT);
  pinMode(PIN_PUMP2_PWM, OUTPUT);
  pinMode(PIN_PUMP2_DIR, OUTPUT);

  stopAllPayloads();
  lastHeartbeatMs = millis();

  Serial.begin(SERIAL_BAUD);
  while (!Serial && millis() < 2000) {
    ;
  }
}

void loop() {
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n') {
      lineBuf[lineLen] = '\0';
      handleLine(lineBuf);
      lineLen = 0;
    } else if (c != '\r') {
      if (lineLen < LINE_BUF_SIZE - 1) {
        lineBuf[lineLen++] = c;
      } else {
        lineLen = 0;
        sendErr(0, ERR_MALFORMED_FRAME, "line exceeded buffer");
      }
    }
  }

  unsigned long nowMs = millis();
  if (!failsafeTriggered && (unsigned long)(nowMs - lastHeartbeatMs) > HEARTBEAT_TIMEOUT_MS) {
    stopAllPayloads();
    failsafeTriggered = true;
  }
}
