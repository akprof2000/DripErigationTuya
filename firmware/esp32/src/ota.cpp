// ota.cpp 🔄 Обновление прошивки через облако Tuya (порт mpy/lib/ota.py) на OTA-разделы ESP32.
//
// Образ качается потоком из HttpResponse.client в Update (Update.h): Update.begin(size),
// Update.setMD5(md5), Update.write() блоками по 4 КБ, Update.end(true) — библиотека сама
// пишет во второй OTA-раздел, сверяет md5 и назначает раздел загрузочным.
// Прогресс — протокол 16 {"progress":"50","firmwareType":N} раз в 10 %.
#include "ota.h"
#include <HTTPClient.h>
#include <WiFiClient.h>
#include <WiFiClientSecure.h>

#include <Update.h>
#include <esp_ota_ops.h>
#include <esp_task_wdt.h>

#include "http.h"
#include "log.h"
#include "storage.h"
#include "tls.h"

namespace {
constexpr const char* OTA_DIR = "/ota";
constexpr const char* APPLY = "/ota/apply.json";
constexpr size_t BLOCK = 4096;                 // блок OTA-раздела
constexpr uint32_t DOWNLOAD_TIMEOUT_MS = 30000;

// статусы tuya.device.upgrade.status.update (tuya_ota.h)
constexpr int ST_UPGRADING = 2, ST_DONE = 3, ST_FAILED = 4;
constexpr int ST_DOWNLOAD_START = 10, ST_DOWNLOAD_DONE = 11, ST_DOWNLOAD_ERROR = 40;

// Облако отдаёт size как число или строку — принимаем оба варианта
long numField(JsonObjectConst o, const char* key) {
  JsonVariantConst v = o[key];
  if (v.is<const char*>()) return atol(v.as<const char*>());
  return v.as<long>();
}
}  // namespace

// Ядро Arduino по умолчанию подтверждает новую прошивку сразу в initArduino(); с этой функцией
// оно оставляет её «на проверке» (ESP_OTA_IMG_PENDING_VERIFY), и откат отменяет только confirm()
// после минуты онлайн — как задумано в ota.h. Любая перезагрузка до confirm() → откат загрузчиком.
extern "C" bool verifyRollbackLater() { return true; }

void Ota::confirm() {
  esp_err_t e = esp_ota_mark_app_valid_cancel_rollback();
  if (e != ESP_OK) LOG_W("ota: confirm: %s", esp_err_to_name(e));   // не «ждёт подтверждения» — норма
}

// ---------------------------------------------------------------- события облака
void Ota::onProtocol(int protocol, JsonObjectConst data) {
  if (protocol != 15) return;   // PRO_UPGD_REQ
  _channel = data["firmwareType"] | 0;
  LOG_I("ota: облако просит обновиться (канал %d)", _channel);
}

// После подключения: доложить версию, завершить прошлое обновление, спросить тихое
void Ota::onConnected() {
  JsonDocument res;
  String err;
  const String applied = readFile(cfgFs(), APPLY);
  if (applied.length()) {
    JsonDocument a;
    if (deserializeJson(a, applied) == DeserializationError::Ok) {
      JsonDocument d;
      d["type"] = a["type"] | 0;
      d["upgradeStatus"] = ST_DONE;
      if (!_tuya.atopDev("tuya.device.upgrade.status.update", "4.1", d.as<JsonObjectConst>(), res, err)) {
        LOG_W("ota: on_connected: %s", err.c_str());
        return;
      }
      LOG_I("ota: обновление до %s завершено", a["version"] | "?");
    }
    cfgFs().remove(APPLY);
  }
  {
    JsonDocument v;
    JsonObject e = v.to<JsonArray>().add<JsonObject>();
    e["otaChannel"] = 0;
    e["protocolVer"] = "2.3";
    e["baselineVer"] = "40.07";
    e["softVer"] = _version;
    String versions;
    serializeJson(v, versions);
    JsonDocument d;
    d["versions"] = versions;   // облако ждёт строку JSON, а не массив
    if (!_tuya.atopDev("tuya.device.versions.update", "4.1", d.as<JsonObjectConst>(), res, err)) {
      LOG_W("ota: on_connected: %s", err.c_str());
      return;
    }
  }
  JsonDocument d;
  d["type"] = 0;
  if (!_tuya.atopDev("tuya.device.upgrade.silent.get", "4.4", d.as<JsonObjectConst>(), res, err)) {
    LOG_W("ota: on_connected: %s", err.c_str());
    return;
  }
  JsonObjectConst info = res.as<JsonObjectConst>();
  if (!_waiting.isNull()) return;   // tick() will resume the already pending update
  if (info["httpsUrl"].is<const char*>()) {
    LOG_I("ota: есть тихое обновление до %s", info["version"] | "?");
    run(info);
  } else {
    LOG_I("ota: версия %s доложена, обновлений нет", _version.c_str());
  }
}

void Ota::tick() {
  if (!_waiting.isNull()) {
    if (!_tuya.online()) {
      if (releaseNetwork) releaseNetwork();
      return;
    }
    if (networkReady && !networkReady()) return;
    run(_waiting.as<JsonObjectConst>());
    _waiting.clear();
    return;
  }
  if (_channel < 0 || _busy || !_tuya.online()) return;
  const int ch = _channel;
  _channel = -1;
  JsonDocument d, res;
  d["type"] = ch;
  String err;
  if (!_tuya.atopDev("tuya.device.upgrade.get", "4.4", d.as<JsonObjectConst>(), res, err)) {
    LOG_W("ota: upgrade.get: %s", err.c_str());
    return;
  }
  JsonObjectConst info = res.as<JsonObjectConst>();
  if (!info["httpsUrl"].is<const char*>()) {
    LOG_I("ota: обновления нет");
    return;
  }
  run(info);
}

// ---------------------------------------------------------------- само обновление
void Ota::status(int ch, int st) {
  JsonDocument d, res;
  d["type"] = ch;
  d["upgradeStatus"] = st;
  String err;
  if (!_tuya.atopDev("tuya.device.upgrade.status.update", "4.1", d.as<JsonObjectConst>(), res, err)) {
    LOG_W("ota: status %d: %s", st, err.c_str());
  }
}

void Ota::progress(int ch, int pct) {
  JsonDocument d;
  d["progress"] = String(pct);
  d["firmwareType"] = ch;
  _tuya.publish(16, d.as<JsonObjectConst>());
}

void Ota::run(JsonObjectConst info) {
  if (networkReady && !networkReady()) {
    _waiting.set(info);
    if (_waiting.overflowed()) {
      _waiting.clear();
      if (releaseNetwork) releaseNetwork();
      LOG_W("ota: no memory to defer download");
    }
    return;
  }
  _busy = true;
  const int ch = (int)numField(info, "type");
  const long size = numField(info, "size");
  const String url = info["httpsUrl"] | "";
  const String httpUrl = info["url"] | "";
  const String cdnUrl = info["cdnUrl"] | "";
  auto hostOf = [](const String& u) { int a = u.indexOf("://"); if (a < 0) return String("-"); int b = u.indexOf('/', a + 3); return u.substring(0, b < 0 ? u.length() : b); };
  LOG_I("ota: источники: https=%s http=%s cdn=%s", hostOf(url).c_str(), hostOf(httpUrl).c_str(), hostOf(cdnUrl).c_str());
  {
    String keys;
    for (JsonPairConst kv : info) { keys += kv.key().c_str(); keys += ' '; }
    LOG_D("ota: поля задания: %s", keys.c_str());
  }
  String md5 = info["md5"] | "";
  md5.toLowerCase();
  const String version = info["version"] | "?";
  String err;
  LOG_I("ota: %s → %s, %ld байт", _version.c_str(), version.c_str(), size);
  if (size <= 0 || (url.length() == 0 && httpUrl.length() == 0)) {
    err = "в задании нет size/httpsUrl";
  } else {
    status(ch, ST_UPGRADING);
    status(ch, ST_DOWNLOAD_START);
    download(url, httpUrl, (size_t)size, md5, ch, err);
    if (err.length() && cdnUrl.length()) {   // запасной источник — CDN
      LOG_W("ota: %s; пробую CDN", err.c_str());
      err = "";
      download(cdnUrl, "", (size_t)size, md5, ch, err);
    }
  }
  if (err.length()) {
    LOG_E("ota: ошибка: %s", err.c_str());
    status(ch, ST_DOWNLOAD_ERROR);
    status(ch, ST_FAILED);
    _busy = false;
    if (releaseNetwork) releaseNetwork();
    return;
  }
  status(ch, ST_DOWNLOAD_DONE);
  ensureDir(cfgFs(), OTA_DIR);
  JsonDocument a;
  a["version"] = version;
  a["type"] = ch;
  String out;
  serializeJson(a, out);
  if (!writeFile(cfgFs(), APPLY, out)) LOG_W("ota: не удалось записать %s", APPLY);
  progress(ch, 100);
  LOG_I("ota: образ записан, перезагрузка");
  if (onBeforeReboot) onBeforeReboot();
  delay(200);   // дать уйти последним пакетам
  ESP.restart();
  _busy = false;   // недостижимо, для порядка
}

// Открыть поток образа: HTTPClient ядра (http и https, редиректы). nullptr + err при ошибке.
static bool openImage(HTTPClient& http, WiFiClientSecure& tls, WiFiClient& plain, const String& url,
                      String& err) {
  http.setTimeout(DOWNLOAD_TIMEOUT_MS);
  http.setFollowRedirects(HTTPC_STRICT_FOLLOW_REDIRECTS);
  bool ok;
  if (url.startsWith("https://")) {
    tlsConfigure(tls);   // проверка сертификата по корневым CA Tuya (tls.cpp)
    ok = http.begin(tls, url);
  } else {
    ok = http.begin(plain, url);
  }
  if (!ok) { err = "http.begin"; return false; }
  int code = http.GET();
  if (code != HTTP_CODE_OK) {
    err = "HTTP " + String(code) + " (" + HTTPClient::errorToString(code) + ")";
    http.end();
    return false;
  }
  return true;
}

// Скачать образ потоком в Update: сначала httpsUrl, при неудаче — url (http).
bool Ota::download(const String& httpsUrl, const String& httpUrl, size_t size, const String& md5, int ch,
                   String& err) {
  HTTPClient http;
  WiFiClientSecure tls;
  WiFiClient plain;
  String e1;
  bool opened = httpsUrl.length() && openImage(http, tls, plain, httpsUrl, e1);
  if (!opened) {
    LOG_W("ota: https: %s", e1.c_str());
    String e2;
    opened = httpUrl.length() && openImage(http, tls, plain, httpUrl, e2);
    if (!opened) {
      err = "нет связи с сервером образа (" + e1 + "; " + (httpUrl.length() ? e2 : String("http-ссылки нет")) + ")";
      return false;
    }
    LOG_I("ota: качаю по http");
  }
  const int len = http.getSize();
  if (len >= 0 && (size_t)len != size) {
    LOG_W("ota: Content-Length %d ≠ size %u из задания", len, (unsigned)size);
  }
  if (!Update.begin(size)) {   // сам проверяет, что образ влезает в свободный OTA-раздел
    err = String("Update.begin: ") + Update.errorString();
    http.end();
    return false;
  }
  if (md5.length() && !Update.setMD5(md5.c_str())) {
    err = "плохой md5 в задании";
    Update.abort();
    http.end();
    return false;
  }
  uint8_t* buf = (uint8_t*)malloc(BLOCK);
  if (!buf) {
    err = "нет памяти под буфер";
    Update.abort();
    http.end();
    return false;
  }
  WiFiClient& c = *http.getStreamPtr();
  size_t got = 0;
  int lastPct = -1;
  bool ok = true;
  while (got < size) {
    size_t want = size - got;
    if (want > BLOCK) want = BLOCK;
    const uint32_t start = millis();
    int n = 0;
    while (n == 0) {
      if (c.available() > 0) {
        n = c.read(buf, want);
        if (n > 0) break;
        n = 0;
      }
      if (!c.connected()) {
        err = "скачано " + String(got) + " из " + String(size) + " байт";
        ok = false;
        break;
      }
      if (millis() - start >= DOWNLOAD_TIMEOUT_MS) {
        err = "таймаут загрузки на " + String(got) + " байт";
        ok = false;
        break;
      }
      esp_task_wdt_reset();   // скачивание на медленной связи идёт минутами — кормим пёсика
      delay(1);
    }
    if (!ok) break;
    if (Update.write(buf, n) != (size_t)n) {
      err = String("Update.write: ") + Update.errorString();
      ok = false;
      break;
    }
    got += n;
    esp_task_wdt_reset();
    const int pct = (int)((uint64_t)got * 100 / size);
    if (pct - lastPct >= 10) {
      lastPct = pct;
      progress(ch, pct < 99 ? pct : 99);
    }
  }
  free(buf);
  http.end();
  if (!ok) {
    Update.abort();
    return false;
  }
  if (!Update.end(true)) {   // здесь же сверка md5
    err = String("Update.end: ") + Update.errorString();
    Update.abort();
    return false;
  }
  LOG_I("ota: md5 образа сошёлся, %u байт", (unsigned)got);
  return true;
}
