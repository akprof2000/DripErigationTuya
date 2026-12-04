#pragma once
#include <stddef.h>
#include <stdint.h>

// Read returns a byte count, 0 on timeout, -1 on EOF. Append can reject an allocation.
// The wire limit applies to decoded bytes in all three HTTP body framing modes.
template<class Read, class Append>
const char* readHttpBody(int32_t length, bool chunked, Read read, Append append) {
  constexpr size_t limit = 16384;
  if (!chunked && length > int32_t(limit)) return "ответ слишком большой";
  size_t total = 0;
  uint8_t buffer[256 + 1];  // Arduino-ESP32 String::concat(ptr, n) also copies ptr[n]
  do {
    size_t remaining = length < 0 ? limit : size_t(length);
    if (chunked) {
      remaining = 0;
      uint8_t c = 0;
      bool digits = false, whitespace = false, extension = false;
      size_t header = 0;
      while (++header <= 512 && read(&c, 1) == 1 && c != '\r') {
        if (c == ';' && digits) extension = true;
        if (extension) continue;
        if (c == ' ' || c == '\t') { whitespace = digits; continue; }
        if (whitespace) return "chunked: плохой размер";
        unsigned value;
        if (c >= '0' && c <= '9') value = c - '0';
        else if (c >= 'A' && c <= 'F') value = c - 'A' + 10;
        else if (c >= 'a' && c <= 'f') value = c - 'a' + 10;
        else return "chunked: плохой размер";
        digits = true;
        remaining = remaining * 16 + value;
        if (remaining > limit - total) return "ответ слишком большой";
      }
      if (header > 512 || !digits || c != '\r' || read(&c, 1) != 1 || c != '\n')
        return "chunked: плохой заголовок";
      if (!remaining) return nullptr;  // any trailers are discarded when the client closes
    }
    while (remaining) {
      size_t want = remaining < sizeof(buffer) - 1 ? remaining : sizeof(buffer) - 1;
      int n = read(buffer, want);
      if (n < 0) return !chunked && length < 0 ? nullptr : "тело оборвано";
      if (!n) return "таймаут чтения тела";
      if (size_t(n) > want) return "ошибка чтения тела";
      buffer[n] = 0;
      if (!append(buffer, size_t(n))) return "нет памяти под ответ";
      remaining -= size_t(n);
      total += size_t(n);
    }
    if (chunked) {
      uint8_t c;
      if (read(&c, 1) != 1 || c != '\r' || read(&c, 1) != 1 || c != '\n')
        return "chunked: обрыв после блока";
    }
  } while (chunked);
  if (length < 0) {
    int n = read(buffer, 1);
    if (n >= 0) return n ? "ответ слишком большой" : "таймаут чтения тела";
  }
  return nullptr;
}
