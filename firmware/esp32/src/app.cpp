// app.cpp 🔁 Главный цикл контроллера — перенос mpy/lib/app.py
#include "app.h"
#include <esp_system.h>
#include <esp_task_wdt.h>
#include "dp.h"
#include "log.h"
#include "storage.h"

#if LOG_LEVEL == LOG_LEVEL_NONE
#include <esp_log.h>
#endif

static const char* CREDS = "/tuya.json";
static const char* TUYA_STATE = "/tuya_state.json";
static const char* STATE = "/state.json";
static const char* PENDING_PATH = "/pending.jsonl";

static App* s_app = nullptr;

bool App::loadCreds(String& pid, String& uuid, String& authkey) {
  JsonDocument doc;
  String raw = readFile(cfgFs(), CREDS);
  if (raw.isEmpty() || deserializeJson(doc, raw)) return false;
  pid = doc["pid"] | "";
  uuid = doc["uuid"] | "";
  authkey = doc["authkey"] | "";
  return uuid.length() && authkey.length();
}

void App::setup() {
#if LOG_LEVEL == LOG_LEVEL_NONE
  esp_log_level_set("*", ESP_LOG_NONE);  // штатный вывод SDK после запуска приложения
#endif
  s_app = this;
  Serial.begin(115200);
  delay(300);
  _hw.begin();                                   // первым делом реле в «выключено»
  storageBegin();
  LOG_I("Drip Irrigation %s запущен, SD: %s", FW_VERSION, sdPresent() ? "есть" : "нет");
  LOG_I("boot reset_reason=%d", (int)esp_reset_reason());
  _clock.begin();
  _wifi.begin();

  // 📡 без сохранённой сети или с зажатой кнопкой — портал настройки (полив при этом работает)
  if (!_wifi.hasConfig() || _hw.buttonPressed()) _wifi.startPortal();
  _wifi.connect();

  _cfg.load(dataFs(), STATE);
  _dev = new Device(_hw, _cfg, dataFs(), STATE);
  _dev->begin();
  updateFaults();
  _outbox = new Outbox(dataFs(), PENDING_PATH);
  _outbox->begin();
  _alice = AliceLink::open();

  String pid, uuid, authkey;
  if (loadCreds(pid, uuid, authkey)) {
    _tuya = new Tuya(pid, uuid, authkey, FW_VERSION, TUYA_STATE);
    _tuya->begin();
    _tuya->onConnected = [this]() { onConnected(); };
    _tuya->onDps = [this](JsonObjectConst dps) { onDps(dps); };
#if LOG_LEVEL >= LOG_LEVEL_WARN
    _tuya->onReset = []() { LOG_W("tuya: устройство удалено из приложения, ждём новую привязку"); };
#endif
#if LOG_LEVEL >= LOG_LEVEL_INFO
    _tuya->onQrcode = [](const String& url) { LOG_I("tuya: привязка — QR %s", url.c_str()); };
#endif
    _wifi.setQrUrl(_tuya->qrUrl());   // QR привязки — на странице портала
    _ota = new Ota(*_tuya, FW_VERSION);
    _ota->onBeforeReboot = [this]() { shutdown(); };
    if (_alice) {
      _ota->networkReady = [this]() { return _alice->pauseNetwork(); };
      _ota->releaseNetwork = [this]() { _alice->resume(); };
      _tuya->networkReady = _ota->networkReady;
      _tuya->releaseNetwork = _ota->releaseNetwork;
    }
    _tuya->onProtocol = [this](int p, JsonObjectConst d) { _ota->onProtocol(p, d); };
  } else {
    LOG_W("tuya: нет /tuya.json (pid, uuid, authkey) — работаем без облака");
  }

  esp_task_wdt_init(WDT_TIMEOUT_S, true);
  esp_task_wdt_add(nullptr);
  _lastTick = millis();
}

void App::loop() {
  esp_task_wdt_reset();
  uint32_t ms = millis();
  if (ms - _lastTick < TICK_MS) {
    if (_alice) _alice->handle(*_dev, _hw.pcfOk());   // one queued action between valve ticks
    delay(5);
    return;
  }
  _lastTick += TICK_MS;
  if (ms - _lastTick > 5 * TICK_MS) _lastTick = ms;   // долгий сетевой вызов — не догоняем тики
  _upSec++;

  _hw.pollValves();
  updateFaults();

  bool up = _wifi.tick();
  if (_wifi.portalSaved()) {   // в портале сохранили сеть — перезагружаемся на неё
    LOG_I("wifi: сеть сохранена, перезагрузка");
    delay(500);
    shutdown();
    ESP.restart();
  }
  if (_tuya) _tuya->setPaused(!up);
  if (up) {
    if (!_ntpStarted) { _ntpStarted = true; _clock.startNtp(); }
    _clock.tick();
    if (_tuya) {
      _tuya->loop();
      if (_tuya->online() && _outbox->count())
        _outbox->flush([this](JsonObjectConst d, uint32_t t) { return _tuya->push(d, t); }, _clock.unix());
    }
  }
  if (_ota) _ota->tick(up && _tuya->online(), _bootConfirmed);
  bool online = _tuya && _tuya->online();
  // 📡 пока устройство не привязано к Tuya — держим портал (на его странице QR привязки)
  if (_tuya && !_tuya->activated() && !_wifi.portalActive() && _upSec > 5) _wifi.startPortal(true);
  if (online != _wasOnline) {
    _wasOnline = online;
    _onlineSince = online ? _upSec : 0;
  }

  updateFaults();
  // millis() заново: команды из облака (applyDp) ставят таймеры позже `ms`, иначе разница уходит в минус
  if (_alice) _alice->handle(*_dev, _hw.pcfOk());
  _dev->tick(millis(), _clock.unix());

  reportState(false);
  // 🔄 фильтр видит только изменившиеся DP, поэтому раз в минуту прогоняем полный снимок:
  // иначе постоянное значение (та же влажность 44 % часами) не попадало бы в облачную
  // статистику по maxAge, и в почасовых графиках панели были бы дыры
  if (!_retryReport && _upSec - _refreshAt >= REPORT_REFRESH_EVERY_S) {
    _refreshAt = _upSec;
    _retryReport = !queue(_dev->reportedState(), false);
  }
  sendEvents();

#if LOG_LEVEL >= LOG_LEVEL_DEBUG
  if (_upSec % 2 == 0) {   // отладка датчиков: сырые АЦП всех каналов
    char line[96];
    int n = 0;
    for (uint8_t i = 0; i < 8; i++) n += snprintf(line + n, sizeof(line) - n, " %d", _hw.adc(i));
    LOG_D("adc:%s", line);
  }
#endif
  tickSerial();
  tickButton();
  tickLed(up);

  if (_dev->restartRequested() && _restartAt == 0) {
    _restartAt = _upSec + 3;   // дать облаку получить ответ
    LOG_I("перезагрузка по команде из приложения");
  }
  if (_restartAt && _upSec >= _restartAt) { shutdown(); ESP.restart(); }

  // 🔁 новая прошивка после OTA считается удачной, если побыла онлайн минуту
  if (!_bootConfirmed && _onlineSince && _upSec - _onlineSince > STATE_OK_AFTER_S) {
    _bootConfirmed = Ota::confirm();
    if (!_bootConfirmed) _onlineSince = _upSec;   // retry validation after another online minute
  }
}

void App::updateFaults() {
  uint8_t faults = (_hw.faultValves() ? FAULT_VALVES : 0) | (_clock.faultRtc() ? FAULT_RTC : 0);
  if (faults != _dev->faults()) {
    _dev->setFaults(faults);
    LOG_W("Аварии: %s%s", (faults & FAULT_VALVES) ? "клапаны " : "", (faults & FAULT_RTC) ? "время " : "");
  }
}

// ---------------------------------------------------------------- облако
void App::onConnected() {
  if (_wifi.portalActive() && _wifi.connected()) _wifi.stopPortal();   // привязаны — портал больше не нужен
  [[maybe_unused]] const size_t pending = _outbox->count();
  _outbox->flush([this](JsonObjectConst d, uint32_t t) { return _tuya->push(d, t); }, _clock.unix());
  reportState(true);
  LOG_I("облако: подключено, из очереди отправлено %u, свободно %u байт", (unsigned)pending,
        (unsigned)ESP.getFreeHeap());
  if (_ota) _ota->onConnected();
}

void App::onDps(JsonObjectConst dps) {
  bool applied = false;
  JsonDocument ackDoc;
  JsonArray ack = ackDoc.to<JsonArray>();   // коды, которые надо подтвердить отчётом даже без изменения
  for (JsonPairConst kv : dps) {
    uint16_t id = atoi(kv.key().c_str());
    dp::Decoded d;
    String err;
    if (!dp::decode(id, kv.value(), d, err)) { LOG_W("dp %u: %s", id, err.c_str()); continue; }
    if (_dev->applyDp(d.info->code, d.number, d.flag, d.text, millis(), _clock.unix(), err)) {
      LOG_I("dp %s ← %s", d.info->code, kv.value().as<String>().c_str());
      applied = true;
      if (d.info->mode == DpMode::RW) ack.add(d.info->code);
    } else {
      LOG_W("dp %s: %s", d.info->code, err.c_str());
    }
  }
  if (applied) {   // сразу отчитаться, чтобы панель увидела новое состояние
    reportState(ackDoc.overflowed(), ack);
    sendEvents();
  }
}

void App::reportState(bool full, JsonArrayConst acknowledge) {
  full = full || _retryReport;
  _retryReport = true;  // A failed snapshot or delivery is retried in full on the next tick.
  JsonDocument changed;
  JsonObject ch = changed.to<JsonObject>();
  if (!_dev->report(ch, full)) return;
  JsonObjectConst current = _dev->reportedState();
  if (_alice) _alice->publish(*_dev, current, ch);
  for (JsonVariantConst item : acknowledge) {
    const char* code = item.as<const char*>();
    if (!current[code].isNull()) ch[code] = current[code];
  }
  bool qualityChanged = false;
  if (!addSysInfo(ch, full, qualityChanged) || changed.overflowed()) return;
  _retryReport = !queue(ch, full || qualityChanged || !acknowledge.isNull());
}

bool App::queue(JsonObjectConst packet, bool full) {
  if (!packet.size()) return true;
  JsonDocument byId;
  JsonObject ids = byId.to<JsonObject>();
  {
    JsonDocument filtered;
    JsonObject f = filtered.to<JsonObject>();
    _reporter.filter(packet, _upSec, full, f);
    if (filtered.overflowed()) return false;
    if (!f.size()) return true;
#if LOG_LEVEL >= LOG_LEVEL_DEBUG
    String dbg;
    serializeJson(f, dbg);
    LOG_D("dp → %s", dbg.c_str());
#endif
    if (dp::encodeIds(f, ids) != f.size() || byId.overflowed()) return false;
  }
  uint32_t unix = _clock.unix();
  if (_tuya && _tuya->online() && _outbox->count() == 0) {
    if (_tuya->push(ids, 0)) return true;
  }
  return _outbox->put(ids, unix);
}

void App::sendEvents() {
  while (const String* event = _dev->peekEvent()) {
    JsonDocument p;
    JsonObject o = p.to<JsonObject>();
    dp::putString(o, "event", *event);
    if (p.overflowed() || !o["event"].as<JsonString>().size() || !queue(o, true)) break;
    _dev->dropEvent();
  }
}

bool App::addSysInfo(JsonObject packet, bool full, bool& qualityChanged) {
  uint32_t sampled = _dev->sampledAt();
  uint8_t mask = _dev->soilMask();
  qualityChanged = _lastSampleReady != bool(sampled) || mask != _lastSoilMask;
  if (!full && !qualityChanged && _sysAt && _upSec - _sysAt < SYS_INFO_EVERY_S) return true;
  // Tuya retains individual DPs. Recovery must replace every newly available
  // reading in the same report as its validity bit, even below reporter.delta.
  if (qualityChanged && !full) {
    for (JsonPairConst reading : _dev->reportedState()) packet[reading.key()] = reading.value();
  }
  JsonDocument extra;
  extra["heap"] = ESP.getFreeHeap();
  extra["heap_min"] = ESP.getMinFreeHeap();
  extra["heap_max_block"] = ESP.getMaxAllocHeap();
  extra["rssi"] = _wifi.rssi();
  extra["sd"] = sdPresent() ? 1 : 0;
  extra["pending"] = _outbox->count();
  extra["rtc"] = _clock.rtcPresent() ? 1 : 0;
  extra["valves"] = _hw.pcfOk() ? 1 : 0;
  extra["sensors"] = mask == 0xff ? 1 : 0;
  extra["soil_mask"] = mask;
  if (sampled) extra["sampled_at"] = sampled;
  else extra["sampled_at"] = nullptr;
  if (extra.overflowed()) return false;
  String info = _dev->sysInfo(_clock.unix(), extra.as<JsonObjectConst>());
  if (info.isEmpty()) return false;
  dp::putString(packet, "sys_info", info);
  _lastSoilMask = mask;
  _lastSampleReady = bool(sampled);
  _sysAt = _upSec;
  LOG_I("sys_info: heap %u, min %u, max block %u, rssi %d, очередь %u", (unsigned)ESP.getFreeHeap(),
        (unsigned)ESP.getMinFreeHeap(), (unsigned)ESP.getMaxAllocHeap(), _wifi.rssi(), (unsigned)_outbox->count());
  return true;
}

void App::shutdown() {
  _dev->loadsOff();
  _dev->save();
}

void App::tickButton() {
  if (_hw.buttonPressed()) {
    if (_buttonSince == 0) _buttonSince = millis();
    else if (millis() - _buttonSince > BUTTON_PORTAL_MS && !_wifi.portalActive()) {
      LOG_I("кнопка: портал настройки Wi-Fi");
      _wifi.startPortal();
    }
  } else {
    _buttonSince = 0;
  }
}

// 💡 горит — на связи с облаком; мигает раз в секунду — Wi-Fi есть, облака нет; частое — нет Wi-Fi
void App::tickLed(bool wifiUp) {
  bool online = _tuya && _tuya->online();
  if (_wifi.portalActive()) _ledOn = (_upSec % 4) < 2;   // портал: длинные вспышки
  else if (online) _ledOn = true;
  else if (wifiUp) _ledOn = !_ledOn;
  else _ledOn = (_upSec % 2) == 0;
  _hw.led(_ledOn);
}

// 🔧 сервисные команды из COM-порта (наладка платы): "relays" — щёлкнуть каждым реле по очереди
void App::tickSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c != 10 && c != 13) {   // LF / CR - end of line
      if (_cmd.length() < 32) _cmd += c;
      continue;
    }
    String cmd = _cmd;
    _cmd = "";
    cmd.trim();
    if (cmd == "relays") relayTest();
    else if (cmd == "state") {
      char valves[Hardware::N + 1] = {};
      for (uint8_t i = 0; i < Hardware::N; i++) valves[i] = _hw.valveOpen(i) ? '1' : '0';
      Serial.printf("состояние: клапаны %s, насос %d, налив %d, дренаж %d, GPIO насос %d налив %d дренаж %d\n",
                    valves, _hw.pumpOn(), _hw.fillOn(), _hw.drainOn(), digitalRead(pins::PUMP),
                    digitalRead(pins::FILL), digitalRead(pins::DRAIN));
    }
#if LOG_LEVEL >= LOG_LEVEL_INFO
    else if (cmd == "adc") {
      // Sample the same mux/ADC path as calibration, without changing bounds or valve decisions.
      Serial.printf("adc uptime_ms=%lu heap=%u min_heap=%u max_block=%u sd=%d reset_reason=%d\n",
                    (unsigned long)millis(), (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMinFreeHeap(),
                    (unsigned)ESP.getMaxAllocHeap(), sdPresent(), (int)esp_reset_reason());
      for (uint8_t i = 0; i < NUM_CHANNELS; ++i) {
        const auto& channel = _cfg.channels[i];
        Serial.printf("adc ch=%u raw=%d wet=%d dry=%d\n", (unsigned)(i + 1), _hw.adc(i),
                      channel.minVal, channel.maxVal);
      }
    }
#endif
    else if (cmd == "flow") {
      uint32_t ago = _hw.msSinceLastPulse();
      const auto pulses = _hw.totalPulses();
      Serial.printf("расходомер: импульсов %lu (%.3f л), %.2f л/мин, последний %s назад, GPIO%d = %d\n",
                    (unsigned long)pulses, pulses / PULSES_PER_LITER, _hw.flowLpm(),
                    ago == 0xFFFFFFFF ? "никогда" : (String(ago / 1000.0f, 1) + " с").c_str(),
                    pins::FLOW, digitalRead(pins::FLOW));
    }
    else if (cmd.length()) Serial.printf("команда «%s» не знакома (есть: relays, state, flow)\n", cmd.c_str());
  }
}

void App::relayTest() {
  auto hold = [](uint32_t ms) {
    for (uint32_t t = 0; t < ms; t += 100) { esp_task_wdt_reset(); delay(100); }
  };
  Serial.print("тест реле начат\n");
  _hw.allOff();
  for (uint8_t i = 0; i < Hardware::N; i++) {
    Serial.printf("тест: клапан %u ВКЛ\n", (unsigned)i + 1);
    _hw.setValve(i, true);
    hold(1500);
    _hw.setValve(i, false);
    hold(500);
  }
  Serial.print("тест: насос ВКЛ\n");   _hw.setPump(true);  hold(1500); _hw.setPump(false);  hold(500);
  Serial.print("тест: налив ВКЛ\n");   _hw.setFill(true);  hold(1500); _hw.setFill(false);  hold(500);
  Serial.print("тест: дренаж ВКЛ\n");  _hw.setDrain(true); hold(1500); _hw.setDrain(false);
  Serial.print("тест реле закончен\n");
}
