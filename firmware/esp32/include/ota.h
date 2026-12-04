// ota.h 🔄 Обновление прошивки через облако Tuya (порт mpy/lib/ota.py) на OTA-разделы ESP32.
//
//  1. MQTT протокол 15 (PRO_UPGD_REQ) с firmwareType → tick() спрашивает tuya.device.upgrade.get
//     (httpsUrl, size, md5, version), шлёт статус 2 «обновляюсь» (tuya.device.upgrade.status.update);
//  2. образ качается потоком в Update (ArduinoOTA Update.h), прогресс — протокол 16
//     {"progress":"50","firmwareType":N}, md5 проверяется Update.setMD5;
//  3. записывается /ota/apply.json {version,type}, вызывается onBeforeReboot, ESP.restart();
//  4. после подключения плата сообщает фактическую версию через tuya.device.versions.update
//     ([{otaChannel:0, protocolVer:"2.3", baselineVer:"40.07", softVer}]), tuya.device.upgrade.silent.get
//     (тихое обновление, назначенное пока устройство было выключено).
// Статус 3 отправляем лишь после подтверждения загрузки ожидаемой версии, при откате — статус 4.
// Откат: загрузчик ESP-IDF ждёт confirm() (esp_ota_mark_app_valid_cancel_rollback) —
// app даёт его, побыв минуту онлайн; если прошивка перезагрузилась раньше — откат автоматически.
#pragma once
#include <Arduino.h>
#include <ArduinoJson.h>
#include <functional>
#include "tuya.h"
#include "ota_schedule.h"

class Ota {
 public:
  Ota(Tuya& tuya, const String& version) : _tuya(tuya), _version(version) {}
  void onProtocol(int protocol, JsonObjectConst data);   // подписать на tuya.onProtocol
  void onConnected();                                    // подписать на tuya.onConnected (после отчёта DP)
  void tick(bool online, bool bootConfirmed);                                           // из главного цикла, когда online
  bool busy() const { return _busy; }
  std::function<void()> onBeforeReboot;                  // погасить нагрузки, сохранить состояние
  std::function<bool()> networkReady;                    // wait for optional WebSocket to release TLS
  std::function<void()> releaseNetwork;

  static bool confirm();                                 // текущая прошивка рабочая (отменить откат)

 private:
  Tuya& _tuya;
  String _version;
  static constexpr const char* APPLY = "/ota/apply.json";
  static constexpr int ST_DONE = 3, ST_FAILED = 4;
  OtaSchedule _schedule;
  String _applyVersion;       // target saved before reboot
  String _attemptedVersion;   // coalesce repeat offers for a failed or rolled-back image
  uint32_t _attemptedAt = 0;
  int _applyChannel = 0;
  bool _markerPending = false;
  uint32_t _markerRetryAt = 0;
  bool _busy = false;
  bool _networkClaimed = false;
  void release();
  bool readMarker();
  bool request(OtaJob job, String& err);
  void run(JsonObjectConst info);
  bool download(const String& httpsUrl, const String& httpUrl, size_t size, const String& md5, int ch,
                const String& version, String& err);
  void status(int ch, int st);
  void progress(int ch, int pct);
};
