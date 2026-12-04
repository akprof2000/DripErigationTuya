// storage.h 💾 Файловые системы контроллера.
//
// cfgFs()  — LittleFS во флеше ESP32: всегда есть. Здесь /tuya.json (лицензия),
//            /wifi.json, /tuya_state.json (привязка), /ota/apply.json.
// dataFs() — SD-карта (VSPI, CS 5), если вставлена, иначе та же LittleFS.
//            Здесь /state.json (настройки полива) и /pending.jsonl (очередь отчётов).
#pragma once
#include <Arduino.h>
#include <ArduinoJson.h>
#include <FS.h>
#include <utility>

bool storageBegin();          // смонтировать LittleFS (форматируя при первом запуске) и попробовать SD
fs::FS& cfgFs();
fs::FS& dataFs();
bool sdPresent();             // карта смонтирована

// 📄 Прочитать файл целиком (пусто, если нет) / записать атомарно (через .tmp + rename)
String readFile(fs::FS& fs, const char* path);
enum class FileStatus { Missing, Present, Error };
FileStatus fileStatus(fs::FS& fs, const char* path, size_t* size = nullptr);
bool recoverFile(fs::FS& fs, const char* path);
bool writeFile(fs::FS& fs, const char* path, const String& data);
bool writeFileWith(fs::FS& fs, const char* path, bool (*writeContents)(File&, const void*), const void* context);
template <typename Writer>
auto writeFile(fs::FS& fs, const char* path, const Writer& writer) -> decltype(writer(std::declval<File&>()), bool()) {
  return writeFileWith(fs, path, [](File& f, const void* ctx) { return (*static_cast<const Writer*>(ctx))(f); }, &writer);
}
bool writeJsonFile(fs::FS& fs, const char* path, const JsonDocument& doc);
bool ensureDir(fs::FS& fs, const char* path);   // создать каталог, если нет
