// OTA control plane: schedule metadata calls outside MQTT callbacks and reserve TLS before ATOP.
#include "ota.h"
#include <esp_ota_ops.h>
#include "log.h"
#include "storage.h"

bool Ota::confirm() {
  esp_err_t e = esp_ota_mark_app_valid_cancel_rollback();
  if (e != ESP_OK) LOG_W("ota: confirm: %s", esp_err_to_name(e));
  return e == ESP_OK;
}

void Ota::onProtocol(int protocol, JsonObjectConst data) {
  if (protocol != 15) return;
  const int channel = data["firmwareType"] | 0;
  LOG_I("ota: request channel=%d", channel);
  if (channel == 0) _schedule.add(OtaJob::Requested, millis());
}

void Ota::onConnected() {
  const uint32_t now = millis();
  _schedule.add(OtaJob::Version, now);
  _schedule.add(OtaJob::Silent, now);
  JsonDocument marker;
  const String saved = readFile(cfgFs(), APPLY);
  if (saved.length() && !deserializeJson(marker, saved)) {
    _applyVersion = marker["version"] | "";
    _applyChannel = marker["type"] | 0;
    if (_applyVersion.length()) {
      if (!(marker["failureReported"] | false)) _schedule.add(OtaJob::Applied, now);
    }
  }
}

void Ota::release() {
  if (_networkClaimed && releaseNetwork) releaseNetwork();
  _networkClaimed = false;
}

void Ota::tick(bool online, bool bootConfirmed) {
  const bool verifying = _applyVersion == _version && !bootConfirmed;
  const OtaJob job = _schedule.next(millis(), !verifying, !verifying);
  if (!online || job == OtaJob::None) {
    release();
    return;
  }
  if (!_networkClaimed) {
    _networkClaimed = true;
    LOG_I("ota: waiting for TLS, heap=%u largest=%u", ESP.getFreeHeap(), ESP.getMaxAllocHeap());
  }
  if (networkReady && !networkReady()) return;   // normal loop continues handling MQTT and I/O
  String err;
  if (request(job, err)) {
    _schedule.done(job);
  } else {
    const unsigned retry = _schedule.failed(job, millis());
    LOG_W("ota: ATOP failed: %s; retry_s=%u heap=%u largest=%u",
          err.c_str(), retry, ESP.getFreeHeap(), ESP.getMaxAllocHeap());
    release();
  }
}

// Called only by tick(), after the optional WebSocket has released its TLS buffers.
bool Ota::request(OtaJob job, String& err) {
  JsonDocument data, result;
  if (job == OtaJob::Version) {
    JsonDocument versions;
    JsonObject entry = versions.to<JsonArray>().add<JsonObject>();
    entry["otaChannel"] = 0;
    entry["protocolVer"] = "2.3";
    entry["baselineVer"] = "40.07";
    entry["softVer"] = _version;
    String encoded;
    serializeJson(versions, encoded);
    data["versions"] = encoded;
    if (!_tuya.atopDev("tuya.device.versions.update", "4.1", data.as<JsonObjectConst>(), result, err)) return false;
    LOG_I("ota: registered running version %s", _version.c_str());
    return true;
  }
  if (job == OtaJob::Applied) {
    const int outcome = _applyVersion == _version ? ST_DONE : ST_FAILED;
    data["type"] = _applyChannel;
    data["upgradeStatus"] = outcome;
    if (!_tuya.atopDev("tuya.device.upgrade.status.update", "4.1", data.as<JsonObjectConst>(), result, err)) return false;
    LOG_I("ota: target=%s running=%s status=%d", _applyVersion.c_str(), _version.c_str(), outcome);
    if (outcome == ST_DONE) {
      if (cfgFs().remove(APPLY)) _applyVersion = "";
    } else {
      // Keep the rejected version through cold boots; a new image supersedes this marker.
      JsonDocument rejected;
      rejected["version"] = _applyVersion;
      rejected["type"] = _applyChannel;
      rejected["failureReported"] = true;
      String saved;
      serializeJson(rejected, saved);
      if (!writeFile(cfgFs(), APPLY, saved)) LOG_W("ota: could not persist rollback status");
    }
    return true;
  }
  data["type"] = 0;
  const char* api = job == OtaJob::Requested ? "tuya.device.upgrade.get" : "tuya.device.upgrade.silent.get";
  if (!_tuya.atopDev(api, "4.4", data.as<JsonObjectConst>(), result, err)) return false;
  const auto info = result.as<JsonObjectConst>();
  if (!info["httpsUrl"].is<const char*>()) {
    LOG_I("ota: %s: no update", api);
    return true;
  }
  const String target = info["version"] | "";
  const bool rolledBack = target == _applyVersion && _applyVersion != _version;
  const bool repeated = target == _attemptedVersion;
  const bool mayRetry = job == OtaJob::Requested && millis() - _attemptedAt >= 30000;
  if (!target.length() || target == _version || rolledBack || (repeated && !mayRetry)) {
    LOG_W("ota: skipping target '%s' (running %s, previous attempt '%s')",
          target.c_str(), _version.c_str(), _attemptedVersion.c_str());
    return true;
  }
  _attemptedVersion = target;
  run(info);
  _attemptedAt = millis();   // a failed download can be retried explicitly after 30 seconds
  return true;
}
