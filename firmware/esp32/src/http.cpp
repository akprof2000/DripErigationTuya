// http.cpp 🌐 Свой HTTP/1.1-клиент поверх WiFiClientSecure (порт http_open/http_post из compat.py).
//
// Почему не HTTPClient из Arduino: iot-dns Tuya отвечает 426 на HTTP/1.0 и нам нужен доступ
// к открытому соединению для потокового чтения образа OTA. Читаем заголовки побайтно
// (их ~300 байт), поэтому «лишние» байты тела в буфере не остаются — тело читается из client.
//
// WiFiClientSecure::read() не блокирует: возвращает -1, если в TLS-буфере пусто. Поэтому все
// чтения идут через readSome() с опросом available() до истечения таймаута.
#include "http.h"
#include "http_body.h"

#include "log.h"
#include "tls.h"

static const char* UA = "TUYA_IOT_SDK";   // как в TuyaOpen; iot-dns и ATOP на него не ругаются

bool parseUrl(const String& url, String& host, uint16_t& port, String& path, bool& tls) {
  int p = url.indexOf("://");
  if (p < 0) return false;
  const String scheme = url.substring(0, p);
  if (scheme == "https") {
    tls = true;
  } else if (scheme == "http") {
    tls = false;
  } else {
    return false;
  }
  const String rest = url.substring(p + 3);
  int slash = rest.indexOf('/');
  String hostPort = slash < 0 ? rest : rest.substring(0, slash);
  path = slash < 0 ? String("/") : rest.substring(slash);
  int colon = hostPort.indexOf(':');
  if (colon >= 0) {
    port = (uint16_t)hostPort.substring(colon + 1).toInt();
    host = hostPort.substring(0, colon);
  } else {
    port = tls ? 443 : 80;
    host = hostPort;
  }
  return host.length() > 0 && port != 0;
}

// Прочитать до n байт. > 0 — прочитано, 0 — таймаут, -1 — соединение закрыто.
static int readSome(WiFiClientSecure& c, uint8_t* buf, size_t n, uint32_t timeoutMs) {
  const uint32_t start = millis();
  for (;;) {
    int avail = c.available();
    if (avail > 0) {
      int got = c.read(buf, n);
      if (got > 0) return got;
    }
    if (!c.connected()) return -1;
    if (millis() - start >= timeoutMs) return 0;
    delay(1);
  }
}

bool httpOpen(const char* method, const String& url, const uint8_t* body, size_t bodyLen,
              const char* contentType, HttpResponse& resp, uint32_t timeoutMs) {
  String host, path;
  uint16_t port;
  bool tls;
  resp.status = 0;
  resp.length = -1;
  resp.chunked = false;
  if (!parseUrl(url, host, port, path, tls)) {
    LOG_E("http: плохой URL");
    return false;
  }
  if (!tls) {   // облако Tuya всегда https; WiFiClientSecure не умеет открытый TCP
    LOG_E("http: поддерживается только https (%s)", host.c_str());
    return false;
  }
  WiFiClientSecure& c = resp.client;
  c.stop();
  tlsConfigure(c);   // проверка сертификата по корневым CA Tuya (tls.cpp)
  c.setHandshakeTimeout(timeoutMs / 1000 > 0 ? timeoutMs / 1000 : 1);
  if (!c.connect(host.c_str(), port, (int32_t)timeoutMs)) {
#if LOG_LEVEL >= LOG_LEVEL_WARN
    char eb[96] = "";
    int ec = c.lastError(eb, sizeof(eb));   // -1 обычно DNS/TCP, иначе код mbedtls рукопожатия
    LOG_W("http: нет соединения с %s:%u (%d %s)", host.c_str(), port, ec, eb);
#endif
    return false;
  }
  c.setTimeout(timeoutMs / 1000 > 0 ? timeoutMs / 1000 : 1);

  // Заголовки запроса — ровно как в compat.http_open: HTTP/1.1, Connection: close, identity
  String req;
  if (!req.reserve(256 + path.length() + host.length() + (contentType ? strlen(contentType) : 0))) {
    c.stop();
    return false;
  }
  req += method;
  req += ' ';
  req += path;
  req += " HTTP/1.1\r\nHost: ";
  req += host;
  req += "\r\nConnection: close\r\nAccept-Encoding: identity\r\nUser-Agent: ";
  req += UA;
  req += "\r\n";
  if (body) {
    req += "Content-Length: ";
    req += bodyLen;
    req += "\r\n";
    if (contentType) {
      req += "Content-Type: ";
      req += contentType;
      req += "\r\n";
    }
  }
  req += "\r\n";
  if (c.write((const uint8_t*)req.c_str(), req.length()) != req.length() ||
      (body && bodyLen && c.write(body, bodyLen) != bodyLen)) {
    LOG_W("http: не удалось отправить запрос");
    c.stop();
    return false;
  }

  // Заголовки ответа: читаем побайтно до пустой строки (тело остаётся в client)
  String line;
  line.reserve(128);
  bool first = true;
  uint8_t ch;
  size_t total = 0;
  for (;;) {
    int r = readSome(c, &ch, 1, timeoutMs);
    if (r <= 0) {
      LOG_W("http: обрыв до конца заголовков (%s)", r == 0 ? "таймаут" : "закрыто");
      c.stop();
      return false;
    }
    if (++total > 8192) {
      LOG_W("http: заголовки слишком длинные");
      c.stop();
      return false;
    }
    if (ch == '\r') continue;
    if (ch != '\n') {
      if (!line.concat((char)ch)) { c.stop(); return false; }
      continue;
    }
    if (line.length() == 0) break;   // пустая строка — конец заголовков
    if (first) {                       // "HTTP/1.1 200 OK"
      first = false;
      int sp = line.indexOf(' ');
      resp.status = sp < 0 ? 0 : atoi(line.c_str() + sp + 1);
    } else {
      int colon = line.indexOf(':');
      if (colon > 0) {
        const char* value = line.c_str() + colon + 1;
        if (colon == 14 && !strncasecmp(line.c_str(), "content-length", colon)) {
          resp.length = atol(value);
        } else if (colon == 17 && !strncasecmp(line.c_str(), "transfer-encoding", colon)) {
          line.toLowerCase();
          resp.chunked = line.indexOf("chunked", colon + 1) >= 0;
        }
      }
    }
    line = "";
  }
  if (first) {
    LOG_W("http: нет строки статуса");
    c.stop();
    return false;
  }
  LOG_D("http: %s %s → %d, длина %d", method, host.c_str(), resp.status, (int)resp.length);
  return true;
}

bool httpPostJson(const String& url, const String& body, const char* contentType, JsonDocument& result,
                  String& err, uint32_t timeoutMs) {
  // Arduino 2.x immediately dereferences new sslclient_context in the TLS constructor.
  if (!tlsHeapAvailable(0, sizeof(sslclient_context))) { err = "нет памяти под TLS"; return false; }
  HttpResponse resp;
  if (!httpOpen("POST", url, (const uint8_t*)body.c_str(), body.length(), contentType, resp, timeoutMs)) {
    err = "нет связи";
    return false;
  }
  String data;
  const char* error = readHttpBody(resp.length, resp.chunked,
      [&](uint8_t* buf, size_t len) { return readSome(resp.client, buf, len, timeoutMs); },
      [&](const uint8_t* buf, size_t len) { return data.concat(buf, len); });
  resp.client.stop();
  if (error) { err = error; return false; }
  if (resp.status != 200) {
    err = "HTTP " + String(resp.status) + ": " + data.substring(0, 80);
    return false;
  }
  DeserializationError e = deserializeJson(result, data);
  if (e) {
    err = String("не JSON (") + e.c_str() + "), длина " + data.length() + ", Content-Length " + resp.length + ": " +
          data.substring(0, 120);
    return false;
  }
  return true;
}
