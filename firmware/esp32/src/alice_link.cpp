#include "alice_link.h"
#include <new>
#include <nvs.h>
#include "alice_roots.h"
#include "device.h"
#include "log.h"
#include "storage.h"
#include "tls.h"

namespace {
constexpr uint32_t MAX_TTL = 60;
constexpr size_t SEQ_SPACE = sizeof(",\"seq\":2147483647") - 1;
constexpr const char* CONFIG = "/alice.json";

bool snapshotField(const char* code) {
  for (const char* key : {"rain", "night", "drain", "fault", "run_on_rain", "run_on_night"})
    if (!strcmp(code, key)) return true;
  const char* sep = strrchr(code, '_');
  if (!sep || sep[1] < '1' || sep[1] > '8' || sep[2]) return false;
  return !strncmp(code, "mode_", 5) || !strncmp(code, "valve_", 6) ||
         !strncmp(code, "name_", 5) || !strncmp(code, "humidity_", 9);
}

bool textValid(JsonVariantConst v, size_t max, const char* punctuation) {
  if (!v.is<const char*>()) return false;
  JsonString s = v.as<JsonString>();
  if (!s.size() || s.size() > max) return false;
  for (size_t i = 0; i < s.size(); ++i) {
    unsigned char c = s.c_str()[i];
    bool alphanumeric = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9');
    if (!c || (!alphanumeric && !strchr(punctuation, c))) return false;
  }
  return true;
}

bool allowedCommand(const char* key, const char* value) {
  if (!strcmp(key, "command")) return !strcmp(value, "drain");
  if (strcmp(key, "mode_all") &&
      (strncmp(key, "mode_", 5) || key[5] < '1' || key[5] > '8' || key[6])) return false;
  return !strcmp(value, "on") || !strcmp(value, "off") || !strcmp(value, "auto") || !strcmp(value, "greenhouse");
}

// Commit the ID before applying the DP. A reset between the two operations loses the
// action safely. A full journal or an unreadable slot rejects the command.
bool reserveId(const char* id, uint32_t expires, uint32_t now) {
  struct Record { uint32_t expires; char id[65]; };
  nvs_handle_t nvs;
  if (nvs_open("alice_cmd", NVS_READWRITE, &nvs) != ESP_OK) return false;
  bool valid = true;
  char freeKey[5] = {};
  for (int i = 0; i < 16; i++) {
    char key[5];
    snprintf(key, sizeof(key), "c%d", i);
    Record rec{};
    size_t len = sizeof(rec);
    esp_err_t e = nvs_get_blob(nvs, key, &rec, &len);
    if (e != ESP_ERR_NVS_NOT_FOUND &&
        (e != ESP_OK || len != sizeof(rec) || !memchr(rec.id, 0, sizeof(rec.id)))) { valid = false; break; }
    if (e == ESP_OK && !strcmp(id, rec.id)) { valid = false; break; }
    if (!freeKey[0] && (e == ESP_ERR_NVS_NOT_FOUND || rec.expires <= now)) strlcpy(freeKey, key, sizeof(freeKey));
  }
  Record rec{};
  rec.expires = expires;
  strlcpy(rec.id, id, sizeof(rec.id));
  bool saved = valid && freeKey[0] && nvs_set_blob(nvs, freeKey, &rec, sizeof(rec)) == ESP_OK &&
               nvs_commit(nvs) == ESP_OK;
  nvs_close(nvs);
  return saved;
}

bool timely(uint32_t expires, uint32_t now) {
  return tlsTimeValid() && expires > now && expires - now <= MAX_TTL;
}
}

AliceLink::~AliceLink() {
  if (_stateLock) vSemaphoreDelete(_stateLock);
  if (_commands) vQueueDelete(_commands);
  if (_acks) vQueueDelete(_acks);
}

AliceLink* AliceLink::open() {
  auto& fs = sdPresent() && dataFs().exists(CONFIG) ? dataFs() : cfgFs();
  if (!fs.exists(CONFIG)) return nullptr;
  File f = fs.open(CONFIG);
  JsonDocument config;
  if (!f || f.size() > 8192 || deserializeJson(config, f, DeserializationOption::NestingLimit(2))) {
    LOG_W("alice: invalid /alice.json");
    return nullptr;
  }
  auto* link = new (std::nothrow) AliceLink;
  if (link && link->configure(config.as<JsonObjectConst>())) {
    config.clear();
    link->_stateLock = xSemaphoreCreateMutex();
    link->_commands = xQueueCreate(COMMAND_CAPACITY, sizeof(Command));
    // Allow one result from a previous session if it finished concurrently with reconnect.
    link->_acks = xQueueCreate(COMMAND_CAPACITY + 1, sizeof(Ack));
    if (link->_stateLock && link->_commands && link->_acks &&
        xTaskCreate([](void* ctx) { static_cast<AliceLink*>(ctx)->run(); },
                    "alice-wss", 10240, link, 1, nullptr) == pdPASS) {
      LOG_I("alice: configured, control=%d", int(link->_control));
      return link;
    }
  }
  delete link;
  LOG_W("alice: invalid configuration or insufficient memory");
  return nullptr;
}

bool AliceLink::configure(JsonObjectConst config) {
  if (!textValid(config["host"], 253, ".-") || !textValid(config["token"], 512, "-._~+/=")) return false;
  if (!config["control"].isUnbound() && !config["control"].is<bool>()) return false;
  _host = config["host"].as<const char*>();
  _token = config["token"].as<const char*>();
  _control = config["control"] | false;
  if (!config["ca_pem"].isUnbound()) {
    if (!config["ca_pem"].is<const char*>()) return false;
    JsonString ca = config["ca_pem"].as<JsonString>();
    _ca = ca.c_str();
    if (_ca.length() != ca.size() || !_ca.startsWith("-----BEGIN CERTIFICATE-----") ||
        _ca.indexOf("-----END CERTIFICATE-----") < 0) return false;
  }
  return _host.length() == config["host"].as<JsonString>().size() &&
         _token.length() == config["token"].as<JsonString>().size();
}

void AliceLink::publish(const Device& device, JsonObjectConst full, JsonObjectConst changes) {
  uint32_t sampled = device.sampledAt();
  uint8_t mask = device.soilMask();
  if (!_refresh.exchange(false) && sampled == _lastSample && mask == _lastSoilMask && millis() - _lastPublish < 45000) {
    bool needed = false;
    for (JsonPairConst kv : changes) if (snapshotField(kv.key().c_str())) { needed = true; break; }
    if (!needed) return;
  }
  JsonDocument doc;
  doc["v"] = 1;
  doc["type"] = "state";
  if (sampled) doc["sampled_at"] = sampled;
  else doc["sampled_at"] = nullptr;
  JsonObject out = doc["state"].to<JsonObject>();
  out["group_modes"] = true;
  for (JsonPairConst kv : full) {
    const char* code = kv.key().c_str();
    if (kv.value().isNull() || !snapshotField(code)) continue;
    if (!strncmp(code, "valve_", 6)) {
      if (!sampled) continue;
      if (kv.value() == VState::Hyst) {
        // Hysteresis holds the previous output, including one opened manually.
        out[code] = device.relayOpen(code[6] - '1') ? VState::OpenHum : VState::CloseHum;
        continue;
      }
    }
    if (!sampled && (!strcmp(code, "rain") || !strcmp(code, "night") || !strncmp(code, "humidity_", 9))) continue;
    out[kv.key()] = kv.value();
  }
  size_t fields = 5 + 2 * NUM_CHANNELS; // group_modes, drain, fault, two weather settings, modes and names
  if (sampled) fields += 2 + NUM_CHANNELS + __builtin_popcount(mask);
  if (doc.overflowed() || out.size() != fields || measureJson(doc) + SEQ_SPACE >= sizeof(_staging.json) ||
      xSemaphoreTake(_stateLock, 0) != pdTRUE) {
    _refresh = true;
    return;
  }
  serializeJson(doc, _staging.json);
  _staging.at = millis();
  ++_published;
  xSemaphoreGive(_stateLock);
  _lastPublish = _staging.at;
  _lastSample = sampled;
  _lastSoilMask = mask;
}

bool AliceLink::pauseForOta() {
  _paused = true;
  return !_networkActive.load();
}

void AliceLink::handle(Device& device, bool valvesReady) {
  Command cmd;
  if (xQueueReceive(_commands, &cmd, 0) != pdTRUE || cmd.session != _session.load()) return;
  uint32_t now = time(nullptr);
  bool allowed = !_paused && _control && timely(cmd.expires, now) &&
                 ((!device.faults() && valvesReady) || !strcmp(cmd.value, "off"));
  bool ok = false;
  if (allowed && reserveId(cmd.id, cmd.expires, now) && cmd.session == _session.load() &&
      timely(cmd.expires, time(nullptr))) {
    String err;
    ok = cmd.modeMask ? device.applyGroupMode(cmd.modeMask, cmd.value)
                      : device.applyDp(cmd.code, 0, false, cmd.value, millis(), now, err);
  }
  Ack ack{};
  ack.session = cmd.session;
  strlcpy(ack.id, cmd.id, sizeof(ack.id));
  ack.ok = ok;
  if (ack.session == _session.load()) xQueueSend(_acks, &ack, 0);
}

bool AliceLink::sendAck(AliceSocket& socket, const char* id, bool ok) {
  // IDs are validated ASCII with no characters requiring JSON escaping.
  char json[128];
  int n = snprintf(json, sizeof(json), "{\"v\":1,\"type\":\"ack\",\"id\":\"%s\",\"ok\":%s}", id, ok ? "true" : "false");
  return n > 0 && n < (int)sizeof(json) && socket.send(1, json, n);
}

bool AliceLink::command(AliceSocket& socket, char* payload, size_t len, uint8_t& pending) {
  JsonDocument doc;
  if (deserializeJson(doc, payload, len, DeserializationOption::NestingLimit(4)) ||
      doc["type"] != "command" || !textValid(doc["id"], 64, "-_")) return false;
  const char* id = doc["id"];
  JsonObjectConst dps = doc["commands"].as<JsonObjectConst>();
  if (!_control || pending >= COMMAND_CAPACITY || _paused || doc["v"] != 1 || !doc["expires_at"].is<uint32_t>() ||
      !timely(doc["expires_at"], time(nullptr)) || dps.size() != 1) return sendAck(socket, id, false);
  JsonPairConst kv = *dps.begin();
  Command cmd{};
  if (kv.key().size() != strlen(kv.key().c_str())) return sendAck(socket, id, false);
  JsonVariantConst value = kv.value();
  if (!strcmp(kv.key().c_str(), "mode_group")) {
    JsonObjectConst group = value.as<JsonObjectConst>();
    if (group.size() != 2 || !group["mask"].is<uint8_t>() || !group["mask"].as<uint8_t>() ||
        !textValid(group["mode"], 11, "") || !allowedCommand("mode_all", group["mode"].as<const char*>()))
      return sendAck(socket, id, false);
    cmd.modeMask = group["mask"].as<uint8_t>();
    strlcpy(cmd.value, group["mode"].as<const char*>(), sizeof(cmd.value));
  } else {
    if (!textValid(value, 11, "") || !allowedCommand(kv.key().c_str(), value.as<const char*>()))
      return sendAck(socket, id, false);
    strlcpy(cmd.value, value.as<const char*>(), sizeof(cmd.value));
  }
  cmd.session = _session;
  cmd.expires = doc["expires_at"];
  strlcpy(cmd.id, id, sizeof(cmd.id));
  strlcpy(cmd.code, kv.key().c_str(), sizeof(cmd.code));
  if (xQueueSend(_commands, &cmd, 0) != pdTRUE) return sendAck(socket, id, false);
  ++pending;
  return true;
}

bool AliceLink::exchange(AliceSocket& socket) {
  if (!socket.connect(_host, _token, _ca.length() ? _ca.c_str() : ALICE_ROOTS) || _paused) return false;
  xQueueReset(_commands);
  xQueueReset(_acks);
  if (!++_nextSession) ++_nextSession;
  _session = _nextSession;
  LOG_I("alice: connected");
  char input[513];
  Snapshot latest;
  uint32_t sent = _published;
  uint32_t sequence = 0;
  _refresh = true;
  uint8_t pending = 0;
  uint32_t connectedAt = millis();
  while (!_paused && WiFi.isConnected() && tlsTimeValid() && socket.heartbeat()) {
    Ack ack;
    bool ackSent = true;
    while (ackSent && xQueueReceive(_acks, &ack, 0) == pdTRUE) {
      if (ack.session != _session.load()) continue;
      --pending;
      ackSent = sendAck(socket, ack.id, ack.ok);
    }
    if (!ackSent) break;
    uint32_t available = _published;
    if (sent != available && xSemaphoreTake(_stateLock, 0) == pdTRUE) {
      latest = _staging;
      sent = _published;
      xSemaphoreGive(_stateLock);
      if (millis() - latest.at < 55000) {
        if (sequence == INT32_MAX) break;  // a new connection gets its own sequence
        // Replace the outer closing brace in the network task's private copy.
        size_t end = strlen(latest.json) - 1;
        size_t room = sizeof(latest.json) - end;
        int n = snprintf(latest.json + end, room, ",\"seq\":%lu}", (unsigned long)(sequence + 1));
        if (n <= 0 || size_t(n) >= room || !socket.send(1, latest.json, end + n)) break;
        ++sequence;
      }
    }
    size_t len = 0;
    int r = socket.receive(input, sizeof(input), len);
    if (r < 0 || (r == 1 && !command(socket, input, len, pending))) break;
    delay(30);
  }
  _session = 0;
  return millis() - connectedAt > 30000;
}

void AliceLink::run() {
  uint32_t backoff = 1000, lastAttempt = 0, interval = 0;
  for (;;) {
    if (!_paused && _published && WiFi.isConnected() && tlsTimeValid() && millis() - lastAttempt >= interval) {
      _networkActive = true;
      bool stable = false;
      // Two TLS record buffers plus handshake, preserving space for the control loop.
      bool room = ESP.getFreeHeap() >= 56000 && ESP.getMaxAllocHeap() >= 18000;
      if (!_paused && room) {
        AliceSocket socket;
        stable = exchange(socket);
      }
      _networkActive = false;   // socket and its TLS buffers have been released
      backoff = stable ? 1000 : std::min(backoff * 2, uint32_t(60000));
      lastAttempt = millis();
      interval = backoff + esp_random() % 1000;
      if (!_paused) LOG_W("alice: %s; retry in %u s", room ? "disconnected" : "low heap", (unsigned)(backoff / 1000));
    }
    delay(150);
  }
}
