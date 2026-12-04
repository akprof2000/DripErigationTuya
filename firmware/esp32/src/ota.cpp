// ota.cpp 🔄 Обновление прошивки через облако Tuya (порт mpy/lib/ota.py) на OTA-разделы ESP32.
//
// Образ качается потоком из HttpResponse.client в Update (Update.h): Update.begin(size),
// Update.setMD5(md5), Update.write() порциями по 512 байт, Update.end() — библиотека сама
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
constexpr size_t BLOCK = 512;                  // Update собирает сектор 4 КБ в собственном буфере
constexpr uint32_t DOWNLOAD_TIMEOUT_MS = 30000;

// статусы tuya.device.upgrade.status.update (tuya_ota.h)
constexpr int ST_UPGRADING = 2;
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
  _busy = true;
  const int ch = (int)numField(info, "type");
  const long size = numField(info, "size");
  const String url = info["httpsUrl"] | "";
  const String httpUrl = info["url"] | "";
  const String cdnUrl = info["cdnUrl"] | "";
#if LOG_LEVEL >= LOG_LEVEL_INFO
  auto hostOf = [](const String& u) { int a = u.indexOf("://"); if (a < 0) return String("-"); int b = u.indexOf('/', a + 3); return u.substring(0, b < 0 ? u.length() : b); };
  LOG_I("ota: источники: https=%s http=%s cdn=%s", hostOf(url).c_str(), hostOf(httpUrl).c_str(), hostOf(cdnUrl).c_str());
#endif
#if LOG_LEVEL >= LOG_LEVEL_DEBUG
  {
    String keys;
    for (JsonPairConst kv : info) { keys += kv.key().c_str(); keys += ' '; }
    LOG_D("ota: поля задания: %s", keys.c_str());
  }
#endif
  String md5 = info["md5"] | "";
  md5.toLowerCase();
  const String version = info["version"] | "?";
  String err;
  LOG_I("ota: %s → %s, %ld байт", _version.c_str(), version.c_str(), size);
  bool downloaded = false;
  if (version.isEmpty() || md5.length() != strlen(info["md5"] | "")) {
    err = "не удалось прочитать version/md5";
  } else if (size <= 0 || (url.length() == 0 && httpUrl.length() == 0)) {
    err = "в задании нет size/httpsUrl";
  } else {
    status(ch, ST_UPGRADING);
    status(ch, ST_DOWNLOAD_START);
    downloaded = download(url, httpUrl, (size_t)size, md5, ch, version, err);
    if (!downloaded && cdnUrl.length()) {   // запасной источник — CDN
      LOG_W("ota: %s; пробую CDN", err.c_str());
      err = "";
      downloaded = download(cdnUrl, "", (size_t)size, md5, ch, version, err);
    }
  }
  if (!downloaded) {
    LOG_E("ota: ошибка: %s", err.c_str());
    status(ch, ST_DOWNLOAD_ERROR);
    status(ch, ST_FAILED);
    _busy = false;
    release();
    return;
  }
  status(ch, ST_DOWNLOAD_DONE);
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
                   const String& version, String& err) {
  if (!tlsHeapAvailable(0, sizeof(sslclient_context))) { err = "нет памяти под TLS"; return false; }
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
#if LOG_LEVEL >= LOG_LEVEL_WARN
  const int len = http.getSize();
  if (len >= 0 && (size_t)len != size) {
    LOG_W("ota: Content-Length %d ≠ size %u из задания", len, (unsigned)size);
  }
#endif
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
  // Persist the target before Update.end selects a new boot partition. A power loss in
  // between leaves a failed target for the old firmware to report on its next boot.
  JsonDocument marker;
  marker["version"] = version;
  marker["type"] = ch;
  const String previous = readFile(cfgFs(), APPLY);
  if ((!previous.length() && fileStatus(cfgFs(), APPLY) != FileStatus::Missing) ||
      !ensureDir(cfgFs(), OTA_DIR) || !writeJsonFile(cfgFs(), APPLY, marker)) {
    err = "не удалось сохранить маркер OTA";
    Update.abort();
    return false;
  }
  if (!Update.end()) {   // здесь же сверка md5
    err = String("Update.end: ") + Update.errorString();
    Update.abort();
    if (!(previous.length() ? writeFile(cfgFs(), APPLY, previous) : cfgFs().remove(APPLY)))
      LOG_W("ota: не удалось восстановить предыдущий маркер OTA");
    return false;
  }
  LOG_I("ota: md5 образа сошёлся, %u байт", (unsigned)got);
  return true;
}
