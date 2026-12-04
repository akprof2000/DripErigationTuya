// plants.h 🌿 Справочник растений: имя → порог влажности, %.
//
// Файл /plants.ini на SD (или во флеше, если карты нет), строки «Томаты=60».
// При первом запуске создаётся со стандартной таблицей; правится вручную или из панели.
// В облако уходит постранично (DP plants, ≤ 255 байт): «стр/всего|Имя=60;Имя=65».
// Команды из панели (DP plant_cmd): «list:N[:метка]», «add:Имя=60», «del:Имя».
#pragma once
#include <Arduino.h>
#include <FS.h>
#include <memory>

class Plants {
 public:
  static constexpr const char* PATH = "/plants.ini";
  static constexpr size_t PAGE_BYTES = 240;   // запас до лимита строки DP Tuya (255)

  void begin(fs::FS& fs);                 // прочитать файл, при отсутствии — записать стандартный
  bool command(const String& cmd);        // false — команда не выполнена
  const String& page() const { return _page; }
  size_t size() const { return _count; }
  int border(const String& name) const;  // -1, если нет

 private:
  static constexpr size_t NAME_BYTES = 32;
  static constexpr size_t BLOCK_ITEMS = 16;
  struct Item {
    char name[NAME_BYTES + 1];
    uint8_t border;
  };
  fs::FS* _fs = nullptr;
  std::unique_ptr<std::unique_ptr<Item[]>[]> _blocks;
  size_t _blockCapacity = 0;
  size_t _blocksUsed = 0;
  size_t _count = 0;
  String _page;
  size_t _pageNo = 0;
  uint8_t _ver = 0;   // версия стандартной таблицы, с которой создан файл
  bool _writable = false;

  Item& item(size_t index) { return _blocks[index / BLOCK_ITEMS][index % BLOCK_ITEMS]; }
  const Item& item(size_t index) const { return _blocks[index / BLOCK_ITEMS][index % BLOCK_ITEMS]; }
  size_t find(const char* name) const;
  bool reserveItems(size_t count);
  bool append(const Item& entry);
  void shrinkItems(size_t count);
  void loadDefaults();
  bool save(bool defaults = false, size_t omit = SIZE_MAX);
  bool parse(File& file, size_t bytes);
  bool parseLine(const char* line);
  bool buildPage();
  static void cleanName(char (&out)[NAME_BYTES + 1], const char* name, size_t length);
};
