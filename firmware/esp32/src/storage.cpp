// storage.cpp 💾 LittleFS во флеше (настройки, лицензия) и SD-карта (данные), если вставлена.
#include "storage.h"
#include <LittleFS.h>
#include <SD.h>
#include <SPI.h>
#include <algorithm>
#include <cerrno>
#include <sys/stat.h>
#include "log.h"

namespace {
#ifndef SD_FORMAT_IF_EMPTY
#define SD_FORMAT_IF_EMPTY false     // разовая сборка с -DSD_FORMAT_IF_EMPTY=true форматирует карту без FAT
#endif
constexpr int SD_CS = 5;            // VSPI: SCK 18, MISO 19, MOSI 23, CS 5
constexpr int SD_TRIES = 3;
constexpr uint32_t SD_PAUSE_MS = 300;
bool s_sd = false;
constexpr const char* FLASH_MOUNT = "/littlefs";
constexpr const char* SD_MOUNT = "/sd";
}  // namespace

bool storageBegin() {
  if (!LittleFS.begin(true, FLASH_MOUNT)) {      // true — форматировать при первом запуске
    LOG_E("storage: LittleFS не смонтирован");
    return false;
  }
  LOG_I("storage: LittleFS %u/%u КБ", (unsigned)(LittleFS.usedBytes() / 1024),
        (unsigned)(LittleFS.totalBytes() / 1024));
  s_sd = false;
  for (int i = 1; i <= SD_TRIES && !s_sd; i++) {
    if (SD.begin(SD_CS, SPI, 4000000, SD_MOUNT, 5, SD_FORMAT_IF_EMPTY) && SD.cardType() != CARD_NONE) {
      s_sd = true;
      LOG_I("storage: SD %u МБ", (unsigned)(SD.cardSize() / (1024 * 1024)));
    } else {
      SD.end();
      if (i < SD_TRIES) delay(SD_PAUSE_MS);
    }
  }
  if (!s_sd) LOG_W("storage: SD-карты нет, данные во флеше");
  return true;
}

fs::FS& cfgFs() { return LittleFS; }

fs::FS& dataFs() {
  if (s_sd) return SD;
  return LittleFS;
}

bool sdPresent() { return s_sd; }

FileStatus fileStatus(fs::FS& fs, const char* path, size_t* size) {
  const char* mount = &fs == &LittleFS ? FLASH_MOUNT : &fs == &SD ? SD_MOUNT : nullptr;
  char fullPath[256];
  if (!mount || !path || path[0] != '/') return FileStatus::Error;
  const int length = snprintf(fullPath, sizeof(fullPath), "%s%s", mount, path);
  if (length < 0 || (size_t)length >= sizeof(fullPath)) return FileStatus::Error;
  struct stat info;
  if (::stat(fullPath, &info) == 0) {
    if (size) *size = info.st_size;
    return FileStatus::Present;
  }
  return errno == ENOENT ? FileStatus::Missing : FileStatus::Error;
}

bool recoverFile(fs::FS& fs, const char* path) {
  String bak(path);
  if (bak != path || !bak.concat(".bak")) return false;
  const auto backup = fileStatus(fs, bak.c_str());
  if (backup == FileStatus::Missing) return true;
  if (backup == FileStatus::Error) return false;
  switch (fileStatus(fs, path)) {
    case FileStatus::Missing: return fs.rename(bak.c_str(), path);
    case FileStatus::Present: return fs.remove(bak.c_str());
    default: return false;
  }
}

String readFile(fs::FS& fs, const char* path) {
  String out;
  size_t size = 0;
  if (!recoverFile(fs, path) || fileStatus(fs, path, &size) != FileStatus::Present) return out;
  File f = fs.open(path, FILE_READ);
  if (!f || f.isDirectory()) return out;
  // Только небольшие файлы настроек; очереди и справочники читаются потоком.
  if (size > 16384 || (size && !out.reserve(size))) {
    LOG_E("storage: нет памяти под %s (%u байт)", path, (unsigned)size);
    f.close();
    return out;
  }
  uint8_t buf[129];   // String::concat(ptr, n) в этом core копирует также байт ptr[n].
  while (out.length() < size) {
    size_t n = f.read(buf, std::min(sizeof(buf) - 1, size - out.length()));
    if (!n || n >= sizeof(buf)) return String();
    buf[n] = 0;
    if (!out.concat((const char*)buf, n)) return String();
  }
  f.close();
  return out;
}

bool writeFile(fs::FS& fs, const char* path, const String& data) {
  return writeFile(fs, path, [&](File& f) {
    return f.write((const uint8_t*)data.c_str(), data.length()) == data.length();
  });
}

bool writeJsonFile(fs::FS& fs, const char* path, const JsonDocument& doc) {
  if (doc.overflowed()) return false;
  return writeFile(fs, path, [&](File& f) {
    return serializeJson(doc, f) == measureJson(doc);
  });
}

bool writeFileWith(fs::FS& fs, const char* path, bool (*writeContents)(File&, const void*), const void* context) {
  if (!recoverFile(fs, path)) return false;
  String tmp(path), bak(path);
  if (tmp != path || !tmp.concat(".tmp") || bak != path || !bak.concat(".bak")) return false;
  File f = fs.open(tmp.c_str(), FILE_WRITE);
  if (!f) {
    LOG_E("storage: не открыть %s", tmp.c_str());
    return false;
  }
  const bool ok = writeContents(f, context);
  const size_t written = f.position();
  f.close();
  size_t closedSize = 0;
  const bool complete = fileStatus(fs, tmp.c_str(), &closedSize) == FileStatus::Present && closedSize == written;
  if (!ok || !complete) {
    fs.remove(tmp.c_str());
    return false;
  }
  if (fs.rename(tmp.c_str(), path)) return true;
  // FAT не заменяет существующий файл. До успешного rename хранится прежняя версия.
  if (fileStatus(fs, path) != FileStatus::Present || !fs.rename(path, bak.c_str())) return false;
  if (!fs.rename(tmp.c_str(), path)) {
    LOG_E("storage: не переименовать %s -> %s", tmp.c_str(), path);
    fs.rename(bak.c_str(), path);   // при сбое recoverFile повторит перед следующим доступом
    return false;
  }
  fs.remove(bak.c_str());
  return true;
}

bool ensureDir(fs::FS& fs, const char* path) {
  File d = fs.open(path);
  if (d) {
    bool isDir = d.isDirectory();
    d.close();
    if (isDir) return true;
    LOG_E("storage: %s — файл, а не каталог", path);
    return false;
  }
  if (!fs.mkdir(path)) {
    LOG_E("storage: не создать каталог %s", path);
    return false;
  }
  return true;
}
