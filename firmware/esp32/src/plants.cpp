// plants.cpp 🌿 Справочник растений в /plants.ini
#include "plants.h"
#include "log.h"
#include "storage.h"
#include <new>

// 🌱 стандартная таблица: влажность почвы по датчику, ниже которой пора поливать
static const struct { const char* name; uint8_t border; } DEFAULTS[] = {
    {"Томаты", 60},   {"Огурцы", 70},   {"Кабачки", 65},  {"Баклажаны", 65},
    {"Перец", 65},    {"Клубника", 65}, {"Картофель", 60}, {"Морковь", 60},
    {"Свёкла", 60},   {"Капуста", 70},  {"Салат", 70},    {"Зелень", 70},
    {"Редис", 70},    {"Укроп", 60},    {"Петрушка", 60}, {"Лук", 55},
    {"Чеснок", 50},   {"Горох", 60},    {"Фасоль", 60},   {"Тыква", 60},
    {"Арбуз", 50},    {"Дыня", 50},     {"Малина", 60},   {"Смородина", 60},
    {"Цветы", 55},
    // DEFAULTS_VER 2
    {"Патиссоны", 65}, {"Кукуруза", 60}, {"Базилик", 65}, {"Шпинат", 70}, {"Сельдерей", 70},
    // DEFAULTS_VER 3 — стартовые пороги по относительной шкале откалиброванного датчика
    {"Брокколи", 70}, {"Цветная капуста", 70}, {"Кольраби", 70}, {"Лук-порей", 65},
    {"Репа", 65}, {"Редька", 65}, {"Дайкон", 65}, {"Пастернак", 60},
    {"Щавель", 65}, {"Кинза", 60}, {"Руккола", 70},
    {"Крыжовник", 60}, {"Жимолость", 65}, {"Голубика", 70}, {"Ежевика", 65},
    {"Яблоня", 55}, {"Груша", 55}, {"Вишня", 55}, {"Слива", 60},
    {"Розы", 60}, {"Гортензии", 70}, {"Пионы", 55}, {"Флоксы", 65},
};
// 🔢 номер стандартной таблицы: старый файл на SD дополняется новыми растениями,
// удалённые пользователем не возвращаются (добавляется только хвост после прошлой версии)
static const uint8_t DEFAULTS_VER = 3;
static const size_t DEFAULTS_BY_VER[] = {0, 25, 30, 53};   // сколько строк DEFAULTS было в версии N
static constexpr size_t DEFAULTS_COUNT = sizeof(DEFAULTS) / sizeof(DEFAULTS[0]);
static constexpr char VERSION_PREFIX[] = "; defaults=";

void Plants::begin(fs::FS& fs) {
  _fs = &fs;
  shrinkItems(0);
  _ver = 0;
  _writable = false;
  _pageNo = 0;
  if (!_page.reserve(PAGE_BYTES)) {
    LOG_E("plants: нет памяти для страницы справочника");
    return;
  }
  size_t bytes = 0;
  const auto status = recoverFile(fs, PATH) ? fileStatus(fs, PATH, &bytes) : FileStatus::Error;
  if (status == FileStatus::Present) {
    File file = fs.open(PATH, FILE_READ);
    _writable = file && !file.isDirectory() && parse(file, bytes);
  } else {
    _writable = status == FileStatus::Missing;
  }

  if (_writable && (_count || _ver) && _ver < DEFAULTS_VER) {
    const size_t count = _count;
    const uint8_t version = _ver;
    const size_t from = DEFAULTS_BY_VER[_ver == 0 ? 1 : _ver];
    bool complete = true;
    for (size_t i = from; complete && i < DEFAULTS_COUNT; i++) {
      if (find(DEFAULTS[i].name) != _count) continue;
      Item entry{};
      strcpy(entry.name, DEFAULTS[i].name);
      entry.border = DEFAULTS[i].border;
      complete = append(entry);
    }
    _ver = DEFAULTS_VER;
    if (complete && save()) {
      LOG_I("plants: справочник дополнен до версии %u", DEFAULTS_VER);
    } else {
      shrinkItems(count);
      _ver = version;
    }
  } else if (_writable && !_count && !_ver) {
    // Не перезаписываем непустой файл без распознанного справочника.
    _writable = bytes == 0 && reserveItems(DEFAULTS_COUNT);
    if (_writable) {
      loadDefaults();
      if (save()) LOG_I("plants: создан %s (%u растений)", PATH, (unsigned)_count);
    }
  }
  if (!_writable) LOG_E("plants: не загружен полный справочник %s", PATH);
  buildPage();
}

bool Plants::reserveItems(size_t count) {
  const size_t required = (count + BLOCK_ITEMS - 1) / BLOCK_ITEMS;
  if (required > _blockCapacity) {
    size_t capacity = _blockCapacity ? _blockCapacity * 2 : 4;
    if (capacity < required) capacity = required;
    std::unique_ptr<std::unique_ptr<Item[]>[]> blocks(new (std::nothrow) std::unique_ptr<Item[]>[capacity]);
    if (!blocks) return false;
    for (size_t i = 0; i < _blocksUsed; i++) blocks[i] = std::move(_blocks[i]);
    _blocks = std::move(blocks);
    _blockCapacity = capacity;
  }
  while (_blocksUsed < required) {
    _blocks[_blocksUsed].reset(new (std::nothrow) Item[BLOCK_ITEMS]);
    if (!_blocks[_blocksUsed]) return false;
    ++_blocksUsed;
  }
  return true;
}

bool Plants::append(const Item& entry) {
  if (!reserveItems(_count + 1)) return false;
  item(_count++) = entry;
  return true;
}

void Plants::shrinkItems(size_t count) {
  _count = count;
  const size_t required = (count + BLOCK_ITEMS - 1) / BLOCK_ITEMS;
  while (_blocksUsed > required) _blocks[--_blocksUsed].reset();
  if (!count) {
    _blocks.reset();
    _blockCapacity = 0;
  }
}

void Plants::loadDefaults() {
  shrinkItems(DEFAULTS_COUNT);
  _ver = DEFAULTS_VER;
  for (size_t i = 0; i < DEFAULTS_COUNT; i++) {
    strcpy(item(i).name, DEFAULTS[i].name);
    item(i).border = DEFAULTS[i].border;
  }
}

bool Plants::parse(File& file, size_t bytes) {
  uint8_t block[128];
  char line[256];
  String prefix;
  size_t length = 0;
  bool ignoreTail = false;
  const auto finishLine = [&]() {
    line[length] = '\0';
    if (!prefix.length()) return parseLine(line);
    if (!prefix.concat(line, length)) return false;
    const bool ok = parseLine(prefix.c_str());
    prefix = static_cast<const char*>(nullptr);
    return ok;
  };
  file.setBufferSize(sizeof(block));
  while (bytes) {
    const size_t count = bytes < sizeof(block) ? bytes : sizeof(block);
    if (file.read(block, count) != count) return false;
    bytes -= count;
    for (size_t i = 0; i < count; i++) {
      if (block[i] == '\n') {
        if (!finishLine()) return false;
        length = 0;
        ignoreTail = false;
      } else {
        if (!block[i]) return false;
        if (ignoreTail || (!length && !prefix.length() && isspace(block[i]))) continue;
        if (length == sizeof(line) - 1) {
          if (!prefix.length() && (line[0] == '#' || line[0] == '[' ||
              (line[0] == ';' && strncmp(line, VERSION_PREFIX, sizeof(VERSION_PREFIX) - 1) != 0))) {
            ignoreTail = true;
            continue;
          }
          // Для длинных значимых строк выделяем память по мере чтения.
          line[length] = '\0';
          if (!prefix.concat(line, length)) return false;
          length = 0;
        }
        line[length++] = block[i];
      }
    }
  }
  return finishLine();
}

bool Plants::parseLine(const char* line) {
  while (isspace(static_cast<unsigned char>(*line))) ++line;
  if (strncmp(line, VERSION_PREFIX, sizeof(VERSION_PREFIX) - 1) == 0) {
    const long version = strtol(line + sizeof(VERSION_PREFIX) - 1, nullptr, 10);
    _ver = version < 0 ? 0 : version > UINT8_MAX ? UINT8_MAX : version;
    return true;
  }
  if (!*line || *line == ';' || *line == '#' || *line == '[') return true;
  const char* eq = strchr(line, '=');
  if (!eq || eq == line) return true;
  Item entry{};
  cleanName(entry.name, line, eq - line);
  const long value = strtol(eq + 1, nullptr, 10);
  if (!*entry.name || value < 0 || value > 100 || find(entry.name) != _count) return true;
  entry.border = value;
  return append(entry);
}

bool Plants::save(bool defaults, size_t omit) {
  if (!_writable) return false;
  struct SaveContext {
    const Plants& plants;
    bool defaults;
    size_t omit;
  };
  const SaveContext context{*this, defaults, omit};
  const bool ok = writeFileWith(*_fs, PATH, [](File& file, const void* data) {
    const auto& context = *static_cast<const SaveContext*>(data);
    file.setBufferSize(128);
    const auto write = [&](const char* data, size_t length) {
      return file.write(reinterpret_cast<const uint8_t*>(data), length) == length;
    };
    static const char intro[] = "; Справочник растений: имя=порог влажности почвы, %\n"
                                "; ниже порога (минус delta_hum) грядка поливается\n";
    if (!write(intro, sizeof(intro) - 1)) return false;

    char line[NAME_BYTES + 6];
    const unsigned version = context.defaults ? DEFAULTS_VER : context.plants._ver;
    const int header = snprintf(line, sizeof(line), "; defaults=%u\n[plants]\n", version);
    if (!write(line, header)) return false;
    const size_t count = context.defaults ? DEFAULTS_COUNT : context.plants._count;
    for (size_t i = 0; i < count; i++) {
      if (i == context.omit) continue;
      const char* name = context.defaults ? DEFAULTS[i].name : context.plants.item(i).name;
      const unsigned value = context.defaults ? DEFAULTS[i].border : context.plants.item(i).border;
      const int length = snprintf(line, sizeof(line), "%s=%u\n", name, value);
      if (!write(line, length)) return false;
    }
    return true;
  }, &context);
  if (!ok) LOG_E("plants: не записать %s", PATH);
  return ok;
}

void Plants::cleanName(char (&out)[NAME_BYTES + 1], const char* name, size_t length) {
  const auto separator = [](char ch) { return ch == ';' || ch == '=' || ch == '|'; };
  const auto trim = [&](char ch) { return separator(ch) || isspace(static_cast<unsigned char>(ch)); };
  while (length && trim(*name)) { ++name; --length; }
  while (length && trim(name[length - 1])) --length;
  if (length > NAME_BYTES) {
    length = NAME_BYTES;
    // Обрезаем по границе символа UTF-8.
    while (length && (static_cast<unsigned char>(name[length]) & 0xC0) == 0x80) --length;
  }
  for (size_t i = 0; i < length; i++)
    out[i] = separator(name[i]) || name[i] == '\n' || name[i] == '\r' ? ' ' : name[i];
  out[length] = '\0';
}

// Arduino String::equalsIgnoreCase сравнивает побайтно. При обновлении справочника
// пользовательская «брокколи» и стандартная «Брокколи» должны совпадать.
static unsigned nextNameLetter(const uint8_t*& p) {
  unsigned ch = *p++;
  if ((ch == 0xD0 || ch == 0xD1) && (*p & 0xC0) == 0x80) {
    ch = ((ch & 0x1F) << 6) | (*p++ & 0x3F);
    if (ch >= u'А' && ch <= u'Я') return ch + (u'а' - u'А');
    if (ch == u'Ё') return u'ё';
  }
  return (ch >= 'A' && ch <= 'Z') ? ch + ('a' - 'A') : ch;
}

static bool sameName(const char* left, const char* right) {
  auto a = reinterpret_cast<const uint8_t*>(left);
  auto b = reinterpret_cast<const uint8_t*>(right);
  while (*a && *b) {
    if (nextNameLetter(a) != nextNameLetter(b)) return false;
  }
  return *a == *b;
}

int Plants::border(const String& name) const {
  if (!name.length()) return -1;
  const size_t index = find(name.c_str());
  return index < _count ? item(index).border : -1;
}

size_t Plants::find(const char* name) const {
  size_t i = 0;
  while (i < _count && !sameName(item(i).name, name)) ++i;
  return i;
}

// 📄 страница: «номер/всего|Имя=60;Имя=65», не длиннее PAGE_BYTES
bool Plants::buildPage() {
  size_t payloadLimit = PAGE_BYTES - 8;
  for (size_t upperBound = _count; upperBound >= 1000; upperBound /= 10) payloadLimit -= 2;
  size_t page = 0;
  size_t start = 0;
  size_t length = 0;
  size_t first = 0;
  size_t last = _count;
  for (size_t i = 0; i < _count; i++) {
    const auto& entry = item(i);
    const size_t entryLength = strlen(entry.name) + 1 + (entry.border == 100 ? 3 : entry.border >= 10 ? 2 : 1);
    if (length && length + 1 + entryLength > payloadLimit) {
      if (page == _pageNo) { first = start; last = i; }
      ++page;
      start = i;
      length = 0;
    }
    length += (length ? 1 : 0) + entryLength;
  }
  if (_pageNo >= page) {
    _pageNo = page;
    first = start;
  }

  char out[PAGE_BYTES + 1];
  size_t used = snprintf(out, sizeof(out), "%u/%u|", (unsigned)_pageNo, (unsigned)(page + 1));
  for (size_t i = first; i < last; i++) {
    const auto& entry = item(i);
    used += snprintf(out + used, sizeof(out) - used, "%s%s=%u", i == first ? "" : ";",
                     entry.name, (unsigned)entry.border);
  }
  if (!_page.reserve(PAGE_BYTES)) return false;
  _page = out;
  return true;
}

bool Plants::command(const String& cmd) {
  if (!cmd.length() || !_page.reserve(PAGE_BYTES)) return false;
  const char* op = cmd.c_str();
  const char* colon = strchr(op, ':');
  const size_t opLength = colon ? colon - op : cmd.length();
  const char* arg = colon ? colon + 1 : op + opLength;
  const auto is = [&](const char* word) { return strlen(word) == opLength && strncmp(op, word, opLength) == 0; };
  if (is("list")) {
    const long requested = strtol(arg, nullptr, 10);
    _pageNo = requested < 0 ? 0 : static_cast<size_t>(requested);
    return buildPage();
  }
  if (!_writable) return false;

  if (is("add")) {
    const char* eq = strchr(arg, '=');
    if (!eq || eq == arg) return false;
    Item entry{};
    cleanName(entry.name, arg, eq - arg);
    const long value = strtol(eq + 1, nullptr, 10);
    if (!*entry.name || value < 0 || value > 100) return false;
    entry.border = value;
    const size_t index = find(entry.name);
    if (index == _count) {
      if (!append(entry)) return false;
      if (!save()) { shrinkItems(_count - 1); return false; }
    } else {
      const uint8_t previous = item(index).border;
      item(index).border = entry.border;
      if (!save()) { item(index).border = previous; return false; }
    }
  } else if (is("del")) {
    char name[NAME_BYTES + 1];
    cleanName(name, arg, strlen(arg));
    const size_t index = find(name);
    if (index < _count) {
      if (!save(false, index)) return false;
      for (size_t i = index + 1; i < _count; i++) item(i - 1) = item(i);
      shrinkItems(_count - 1);
    }
  } else if (is("reset")) {
    if (!reserveItems(DEFAULTS_COUNT) || !save(true)) {
      shrinkItems(_count);
      return false;
    }
    loadDefaults();
  } else {
    return false;
  }
  _pageNo = 0;
  return buildPage();
}
