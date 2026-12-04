// config.cpp ⚙️ Настройки полива: JSON-файл /state.json, поля как в mpy/lib/device.py Config.
#include "config.h"
#include <ArduinoJson.h>
#include "log.h"
#include "storage.h"

namespace {

// Нет ключа или не тот тип — поле остаётся со значением по умолчанию (как Config.load в device.py)
template <typename T>
void pick(JsonObjectConst o, const char* key, T& field) {
  JsonVariantConst v = o[key];
  if (v.is<T>()) field = v.as<T>();
}

bool pickStr(JsonObjectConst o, const char* key, String& field) {
  JsonVariantConst v = o[key];
  if (!v.is<const char*>()) return true;
  const char* value = v.as<const char*>();
  field = value;
  return field == value;
}

}  // namespace

bool Config::load(fs::FS& fs, const char* path) {
  *this = Config();
  _canSave = false;
  if (!recoverFile(fs, path)) return false;
  size_t bytes = 0;
  const auto state = fileStatus(fs, path, &bytes);
  if (state == FileStatus::Missing) {
    _canSave = true;
    return false;
  }
  if (state != FileStatus::Present || bytes > 16384) return false;
  File file = fs.open(path, FILE_READ);
  if (!file || file.isDirectory()) {
    LOG_W("config: %s нет — умолчания", path);
    return false;
  }
  JsonDocument doc;
  DeserializationError e = deserializeJson(doc, file);
  file.close();
  if (e || !doc.is<JsonObjectConst>()) {
    LOG_E("config: %s не разобран (%s) — умолчания", path, e.c_str());
    return false;
  }
  JsonObjectConst d = doc.as<JsonObjectConst>();
  pick(d, "run_on_rain", runOnRain);
  pick(d, "run_on_night", runOnNight);
  pick(d, "delta_calib", deltaCalib);
  pick(d, "delta_hum", deltaHum);
  pick(d, "boost_pump_valves", boostPumpValves);
  pick(d, "utime_all_closed", utimeAllClosed);
  pick(d, "flow_session", flowSession);
  pick(d, "flow_total", flowTotal);
  pick(d, "clean_flow_per_valve", cleanFlowPerValve);
  pick(d, "clean_flow_drain", cleanFlowDrain);
  pick(d, "clog_threshold", clogThreshold);
  pick(d, "pump_start_sec", pumpStartSec);
  pick(d, "flow_monitor", flowMonitor);
  pick(d, "autocal_no_delay", autocalNoDelay);
  JsonArrayConst chs = d["channels"].as<JsonArrayConst>();
  size_t i = 0;
  for (JsonObjectConst c : chs) {
    if (i >= NUM_CHANNELS) break;
    ChannelCfg& ch = channels[i++];
    if (!pickStr(c, "name", ch.name) || !pickStr(c, "mode", ch.mode)) {
      *this = Config();
      _canSave = false;
      return false;
    }
    if (ch.name == "🌱 Растение") ch.name = "";   // старое умолчание из бота
    pick(c, "border", ch.border);
    pick(c, "min_val", ch.minVal);
    pick(c, "max_val", ch.maxVal);
  }
  int calibV = 0;
  pick(d, "calib_defaults", calibV);
  if (calibV < CALIB_DEFAULTS_VERSION) {   // разово: новые границы датчиков вместо старых 1024/1024 и шума
    for (ChannelCfg& ch : channels) {
      ch.minVal = SOIL_ADC_WET;
      ch.maxVal = SOIL_ADC_DRY;
    }
    LOG_I("config: границы датчиков по умолчанию [%d; %d]", SOIL_ADC_WET, SOIL_ADC_DRY);
  }
  calibDefaults = CALIB_DEFAULTS_VERSION;
  _canSave = true;
  LOG_I("config: %s загружен", path);
  return true;
}

bool Config::save(fs::FS& fs, const char* path) const {
  if (!_canSave) return false;
  JsonDocument doc;
  doc["run_on_rain"] = runOnRain;
  doc["run_on_night"] = runOnNight;
  doc["delta_calib"] = deltaCalib;
  doc["delta_hum"] = deltaHum;
  doc["boost_pump_valves"] = boostPumpValves;
  doc["utime_all_closed"] = utimeAllClosed;
  doc["flow_session"] = flowSession;
  doc["flow_total"] = flowTotal;
  doc["clean_flow_per_valve"] = cleanFlowPerValve;
  doc["clean_flow_drain"] = cleanFlowDrain;
  doc["clog_threshold"] = clogThreshold;
  doc["pump_start_sec"] = pumpStartSec;
  doc["flow_monitor"] = flowMonitor;
  doc["autocal_no_delay"] = autocalNoDelay;
  doc["calib_defaults"] = calibDefaults;
  JsonArray chs = doc["channels"].to<JsonArray>();
  for (uint8_t i = 0; i < NUM_CHANNELS; i++) {
    const ChannelCfg& ch = channels[i];
    JsonObject c = chs.add<JsonObject>();
    c["name"] = ch.name;
    c["border"] = ch.border;
    c["mode"] = ch.mode;
    c["min_val"] = ch.minVal;
    c["max_val"] = ch.maxVal;
  }
  if (doc.overflowed()) {
    LOG_E("config: нет памяти под JSON");
    return false;
  }
  if (!writeJsonFile(fs, path, doc)) {
    LOG_E("config: не сохранён %s", path);
    return false;
  }
  LOG_D("config: сохранён %s", path);
  return true;
}
