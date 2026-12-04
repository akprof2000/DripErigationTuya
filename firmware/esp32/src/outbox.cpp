// outbox.cpp 📬 Очередь отчётов DP на время без связи.
#include "outbox.h"
#include <algorithm>
#include <ctype.h>
#include "log.h"
#include "storage.h"

namespace {
constexpr size_t TRIM_TO = Outbox::MAX_BYTES / 2;
// Исключаем чрезмерные записи из повреждённого файла; обычный снимок DP значительно меньше.
constexpr size_t MAX_RECORD = 16 * 1024;

// Физическая строка JSONL как отдельный источник для ArduinoJson. Даже неполный
// JSON не захватит следующую строку. Подсчёт и обрезка не выделяют память под запись.
struct JsonLine {
  File& file;
  size_t& position;
  size_t end;
  size_t bytes = 0;
  bool done = false, nonblank = false, ioError = false;

  int next() {
    if (done || position >= end) return -1;
    const int c = file.read();
    if (c < 0) { ioError = done = true; return -1; }
    ++position;
    if (c == '\n') { done = true; return -1; }
    ++bytes;
    if (!isspace((unsigned char)c)) nonblank = true;
    return c;
  }
  int read() { return bytes < MAX_RECORD ? next() : -1; }
  void finish() { while (next() >= 0) {} }
};

// Копируем неподтверждённый хвост байт в байт, даже если следующий отчёт не помещается в кучу.
bool keepTail(fs::FS& fs, const char* path, File& src, size_t offset, size_t end) {
  if (!src.seek(offset)) return false;
  return writeFile(fs, path, [&](File& out) {
    uint8_t buf[256];
    while (offset < end) {
      const size_t want = std::min(sizeof(buf), end - offset);
      if (src.read(buf, want) != want || out.write(buf, want) != want) return false;
      offset += want;
    }
    src.close();
    return true;
  });
}
}  // namespace

Outbox::Outbox(fs::FS& fs, const char* path) : _fs(fs), _path(path) {}

void Outbox::begin() {
  _indexed = false;
  // Пока очередь не прочитана, основной цикл должен повторять flush и не обходить её.
  _count = 1;
  if (!recoverFile(_fs, _path.c_str())) return;
  size_t end = 0;
  const auto state = fileStatus(_fs, _path.c_str(), &end);
  if (state == FileStatus::Error) return;
  size_t count = 0;
  if (state == FileStatus::Present) {
    File f = _fs.open(_path.c_str(), FILE_READ);
    if (!f || f.isDirectory()) return;
    for (size_t pos = 0; pos < end;) {
      JsonLine line{f, pos, end};
      line.finish();
      if (line.ioError) return;
      if (line.nonblank) ++count;
    }
  }
  _count = count;
  _indexed = true;
}

bool Outbox::put(JsonObjectConst dpsById, uint32_t unix) {
  if (!_indexed) begin();
  if (!_indexed) return false;
  char tail[32];
  const int tailBytes = snprintf(tail, sizeof(tail), ",\"t\":%lu}\n", (unsigned long)unix);
  constexpr char prefix[] = "{\"dps\":";
  const size_t payload = measureJson(dpsById);
  const size_t bytes = sizeof(prefix) - 1 + payload + tailBytes;
  if (bytes - 1 > MAX_RECORD) return false;
  size_t end = 0;
  if (fileStatus(_fs, _path.c_str(), &end) == FileStatus::Error) return false;
  if (end > MAX_BYTES) {
    if (!trim(end) || fileStatus(_fs, _path.c_str(), &end) != FileStatus::Present) return false;
  }
  // a+ позволяет отделить от новой записи неполную последнюю строку после сбоя питания/записи.
  File f = _fs.open(_path.c_str(), "a+");
  if (!f) return false;
  const size_t start = end;
  size_t separator = 0;
  if (start) {
    if (!f.seek(start - 1)) return false;
    const int last = f.read();
    if (last < 0 || !f.seek(start)) return false;
    if (last != '\n') {
      if (f.write('\n') != 1) return false;
      separator = 1;
    }
  }
  bool ok = f.write((const uint8_t*)prefix, sizeof(prefix) - 1) == sizeof(prefix) - 1 &&
            serializeJson(dpsById, f) == payload &&
            f.write((const uint8_t*)tail, tailBytes) == (size_t)tailBytes;
  f.close();
  size_t size = 0;
  if (!ok || fileStatus(_fs, _path.c_str(), &size) != FileStatus::Present || size != start + separator + bytes) {
    _indexed = false;
    return false;
  }
  ++_count;
  return true;
}

size_t Outbox::flush(std::function<bool(JsonObjectConst dps, uint32_t t)> push, uint32_t now, uint32_t freshSec) {
  if (!_indexed) begin();
  size_t end = 0;
  if (!_indexed || fileStatus(_fs, _path.c_str(), &end) != FileStatus::Present) return 0;
  File f = _fs.open(_path.c_str(), FILE_READ);
  if (!f || f.isDirectory()) return 0;
  size_t pos = 0, consumed = 0, sent = 0;
  while (pos < end) {
    const size_t start = pos;
    JsonLine line{f, pos, end};
    bool retry = false;
    {
      JsonDocument doc;
      const DeserializationError err = deserializeJson(doc, line);
      line.finish();
      if (line.ioError) return sent;   // оригинал остаётся целиком, возможна повторная доставка
      if (!line.nonblank) continue;
      if (line.bytes <= MAX_RECORD && err == DeserializationError::NoMemory) {
        retry = true;
      } else if (line.bytes <= MAX_RECORD && !err && doc["dps"].is<JsonObjectConst>()) {
        uint32_t t = doc["t"].as<uint32_t>();
        if (now && (int64_t)now - t < (int64_t)freshSec) t = 0;
        retry = !push(doc["dps"].as<JsonObjectConst>(), t);
        if (!retry) ++sent;
      }
    }
    if (retry) {
      if (consumed && keepTail(_fs, _path.c_str(), f, start, end))
        _count -= std::min(_count, consumed);
      else if (consumed) _indexed = false;
      return sent;
    }
    ++consumed;   // доставленная либо повреждённая запись
  }
  f.close();
  if (_fs.remove(_path.c_str())) _count = 0;
  return sent;
}

bool Outbox::trim(size_t end) {
  File f = _fs.open(_path.c_str(), FILE_READ);
  if (!f || f.isDirectory()) return false;
  size_t pos = 0, dropped = 0;
  while (end - pos > TRIM_TO) {
    JsonLine line{f, pos, end};
    line.finish();
    if (line.ioError) return false;
    if (line.nonblank) ++dropped;
  }
  if (!keepTail(_fs, _path.c_str(), f, pos, end)) {
    _indexed = false;
    return false;
  }
  _count -= std::min(_count, dropped);
  return true;
}
