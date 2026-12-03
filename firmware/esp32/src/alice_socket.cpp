#include "alice_socket.h"
#include <mbedtls/base64.h>
#include <mbedtls/sha1.h>
#include "tls.h"

namespace {
constexpr uint32_t TIMEOUT_MS = 3500;

uint64_t dateKey(int year, int month, int day, int hour, int minute, int second) {
  return (((((uint64_t(year) * 100 + month) * 100 + day) * 100 + hour) * 100 + minute) * 100 + second);
}
uint64_t dateKey(const mbedtls_x509_time& t) {
  return dateKey(t.year, t.mon, t.day, t.hour, t.min, t.sec);
}
// Arduino-ESP32 2.x disables MBEDTLS_HAVE_TIME_DATE in its precompiled SDK.
bool validDates(const mbedtls_x509_crt* chain) {
  time_t now = time(nullptr);
  struct tm t;
  if (!chain || !tlsTimeValid() || !gmtime_r(&now, &t)) return false;
  uint64_t utc = dateKey(t.tm_year + 1900, t.tm_mon + 1, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec);
  for (; chain; chain = chain->next)
    if (utc < dateKey(chain->valid_from) || utc > dateKey(chain->valid_to)) return false;
  return true;
}

bool hasToken(String value, const char* token) {
  value.toLowerCase();
  int start = 0;
  while (start < (int)value.length()) {
    int end = value.indexOf(',', start);
    if (end < 0) end = value.length();
    String part = value.substring(start, end);
    part.trim();
    if (part == token) return true;
    start = end + 1;
  }
  return false;
}
}

bool AliceSocket::readExact(void* dst, size_t len, uint32_t started) {
  uint8_t* out = static_cast<uint8_t*>(dst);
  while (len && millis() - started < TIMEOUT_MS) {
    int available = _tls.available();
    if (available <= 0) {
      if (!_tls.connected()) return false;
      delay(5);
      continue;
    }
    int n = _tls.read(out, std::min(len, size_t(available)));
    if (n <= 0) return false;
    out += n;
    len -= n;
  }
  return !len;
}

bool AliceSocket::connect(const String& host, const String& authorization, const char* ca) {
  if (!tlsTimeValid()) return false;
  _tls.setCACert(ca);
  _tls.setHandshakeTimeout(5);
  if (!_tls.connect(host.c_str(), 443, TIMEOUT_MS) || !validDates(_tls.getPeerCertificate())) return false;
  uint8_t random[16], key[25]{}, hash[20], expected[29]{};
  size_t out = 0;
  esp_fill_random(random, sizeof(random));
  if (mbedtls_base64_encode(key, sizeof(key), &out, random, sizeof(random))) return false;
  String challenge = String((char*)key) + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
  if (mbedtls_sha1_ret((const uint8_t*)challenge.c_str(), challenge.length(), hash) ||
      mbedtls_base64_encode(expected, sizeof(expected), &out, hash, sizeof(hash))) return false;
  String request;
  if (!request.reserve(host.length() + authorization.length() + 200)) return false;
  request = "GET /device/v1 HTTP/1.1\r\nHost: ";
  request += host;
  request += "\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: ";
  request += (char*)key;
  request += "\r\nAuthorization: Bearer ";
  request += authorization;
  request += "\r\n\r\n";
  if (_tls.print(request) != request.length()) return false;

  bool first = true, upgrade = false, connection = false, accepted = false;
  uint32_t start = millis();
  String line;
  for (size_t total = 0; total < 4096; ++total) {
    char c;
    if (!readExact(&c, 1, start)) return false;
    if (c != '\n') {
      if (line.length() >= 768 || !line.concat(c)) return false;
      continue;
    }
    line.trim();
    if (first) {
      if (line != "HTTP/1.1 101" && !line.startsWith("HTTP/1.1 101 ")) return false;
      first = false;
    } else if (line.isEmpty()) {
      _pingAt = millis();
      return upgrade && connection && accepted;
    } else {
      int sep = line.indexOf(':');
      if (sep <= 0) return false;
      String name = line.substring(0, sep), value = line.substring(sep + 1);
      name.toLowerCase();
      value.trim();
      if (name == "sec-websocket-accept") accepted = value == (char*)expected;
      if (name == "upgrade") upgrade = hasToken(value, "websocket");
      if (name == "connection") connection = hasToken(value, "upgrade");
      if (name == "sec-websocket-extensions" || name == "sec-websocket-protocol") return false;
    }
    line = "";
  }
  return false;
}

bool AliceSocket::send(uint8_t opcode, char* data, size_t len) {
  if (len > UINT16_MAX) return false;
  uint8_t header[8] = {uint8_t(0x80 | opcode), uint8_t(0x80 | (len < 126 ? len : 126))};
  size_t offset = 2;
  if (len >= 126) {
    header[offset++] = len >> 8;
    header[offset++] = len;
  }
  uint8_t* mask = header + offset;
  esp_fill_random(mask, 4);
  if (_tls.write(header, offset + 4) != offset + 4) return false;
  for (size_t i = 0; i < len; i++) data[i] ^= mask[i % 4];
  return !len || _tls.write((uint8_t*)data, len) == len;
}

int AliceSocket::receive(char* buffer, size_t capacity, size_t& length) {
  if (!_tls.available()) return connected() ? 0 : -1;
  uint32_t start = millis();
  uint8_t h[2];
  if (!readExact(h, 2, start) || (h[0] & 0x70) || (h[1] & 0x80)) return -1;
  bool final = h[0] & 0x80;
  uint8_t op = h[0] & 15;
  length = h[1];
  if (length == 127 || (op >= 8 && (!final || length > 125))) return -1;
  if (length == 126) {
    if (!readExact(h, 2, start)) return -1;
    length = uint16_t(h[0]) * 256 + h[1];
    if (length < 126) return -1;
  }
  if (op == 9 || op == 10) {
    char control[125];
    if (!readExact(control, length, start)) return -1;
    if (op == 9) return send(10, control, length) ? 0 : -1;
    _awaitPong = false;
    return 0;
  }
  if (_fragmentOpcode ? op != 0 : (op != 1 && op != 2)) return -1;
  uint8_t messageOpcode = _fragmentOpcode ? _fragmentOpcode : op;
  // API Gateway can return an empty text or binary integration response to each state/ack.
  // Commands are text. A non-empty fragment in a binary message is a protocol error.
  if ((messageOpcode == 2 && length) || _partial + length >= capacity ||
      !readExact(buffer + _partial, length, start)) return -1;
  _partial += length;
  _fragmentOpcode = final ? 0 : messageOpcode;
  if (!final) return 0;
  length = _partial;
  _partial = 0;
  buffer[length] = 0;
  return length ? 1 : 0;
}

bool AliceSocket::heartbeat() {
  uint32_t age = millis() - _pingAt;
  if (_awaitPong) return age < 15000;
  if (age < 25000) return true;
  _awaitPong = true;
  _pingAt = millis();
  return send(9, nullptr, 0);
}
