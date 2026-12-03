// plants.cpp 🌿 Справочник растений в /plants.ini
#include "plants.h"
#include "log.h"
#include "storage.h"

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

void Plants::begin(fs::FS& fs) {
  _fs = &fs;
  String text = readFile(fs, PATH);
  parse(text);
  const bool hasCatalog = !_items.empty() || _ver > 0;  // сохранённый пустой справочник тоже обновляем
  if (hasCatalog && _ver < DEFAULTS_VER) {
    size_t from = DEFAULTS_BY_VER[_ver < 1 ? 1 : _ver];
    for (size_t i = from; i < sizeof(DEFAULTS) / sizeof(DEFAULTS[0]); i++)
      if (border(DEFAULTS[i].name) < 0) _items.push_back({DEFAULTS[i].name, DEFAULTS[i].border});
    _ver = DEFAULTS_VER;
    if (save()) LOG_I("plants: справочник дополнен до версии %u", DEFAULTS_VER);
  }
  if (!hasCatalog) {
    loadDefaults();
    if (save()) LOG_I("plants: создан %s (%u растений)", PATH, (unsigned)_items.size());
  } else {
    LOG_I("plants: %u растений из %s", (unsigned)_items.size(), PATH);
  }
  _pageNo = 0;
  buildPage();
}

void Plants::loadDefaults() {
  _items.clear();
  _ver = DEFAULTS_VER;
  for (auto& d : DEFAULTS) _items.push_back({d.name, d.border});
}

void Plants::parse(const String& text) {
  _items.clear();
  _ver = 0;   // непустой файл без отметки обновляется с первой версии
  int start = 0;
  while (start < (int)text.length()) {
    int end = text.indexOf('\n', start);
    if (end < 0) end = text.length();
    String line = text.substring(start, end);
    start = end + 1;
    line.trim();
    if (line.startsWith("; defaults=")) { _ver = line.substring(11).toInt(); continue; }
    if (!line.length() || line[0] == ';' || line[0] == '#' || line[0] == '[') continue;
    int eq = line.indexOf('=');
    if (eq <= 0) continue;
    String name = clean(line.substring(0, eq));
    int b = line.substring(eq + 1).toInt();
    if (name.length() && b >= 0 && b <= 100 && border(name) < 0) _items.push_back({name, (uint8_t)b});
  }
}

bool Plants::save() {
  if (!_fs) return false;
  String out = "; Справочник растений: имя=порог влажности почвы, %\n"
               "; ниже порога (минус delta_hum) грядка поливается\n"
               "; defaults=" + String(_ver) + "\n[plants]\n";
  for (auto& it : _items) out += it.name + "=" + it.border + "\n";
  bool ok = writeFile(*_fs, PATH, out);
  if (!ok) LOG_E("plants: не записать %s", PATH);
  return ok;
}

String Plants::clean(const String& name) {
  String s = name;
  s.replace(";", " ");
  s.replace("=", " ");
  s.replace("|", " ");
  s.trim();
  return s.substring(0, 32);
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

static bool sameName(const String& left, const String& right) {
  if (left.length() != right.length()) return false;
  if (left.length() == 0) return true;
  auto a = reinterpret_cast<const uint8_t*>(left.c_str());
  auto b = reinterpret_cast<const uint8_t*>(right.c_str());
  while (*a && *b) {
    if (nextNameLetter(a) != nextNameLetter(b)) return false;
  }
  return *a == *b;
}

int Plants::border(const String& name) const {
  for (auto& it : _items)
    if (sameName(it.name, name)) return it.border;
  return -1;
}

// 📄 страница: «номер/всего|Имя=60;Имя=65», не длиннее PAGE_BYTES
void Plants::buildPage() {
  std::vector<String> pages;
  String cur;
  for (auto& it : _items) {
    String e = it.name + "=" + it.border;
    if (cur.length() && cur.length() + 1 + e.length() > PAGE_BYTES - 8) {
      pages.push_back(cur);
      cur = "";
    }
    if (cur.length()) cur += ";";
    cur += e;
  }
  pages.push_back(cur);
  if (_pageNo >= (int)pages.size()) _pageNo = pages.size() - 1;
  _page = String(_pageNo) + "/" + pages.size() + "|" + pages[_pageNo];
}

bool Plants::command(const String& cmd) {
  int colon = cmd.indexOf(':');
  String op = colon < 0 ? cmd : cmd.substring(0, colon);
  String arg = colon < 0 ? "" : cmd.substring(colon + 1);
  if (op == "list") {
    _pageNo = arg.toInt();
  } else if (op == "add") {
    int eq = arg.indexOf('=');
    if (eq <= 0) return false;
    String name = clean(arg.substring(0, eq));
    int b = arg.substring(eq + 1).toInt();
    if (!name.length() || b < 0 || b > 100) return false;
    bool found = false;
    for (auto& it : _items)
      if (sameName(it.name, name)) { it.border = b; found = true; }
    if (!found) _items.push_back({name, (uint8_t)b});
    save();
    _pageNo = 0;
  } else if (op == "del") {
    String name = clean(arg);
    for (size_t i = 0; i < _items.size(); i++)
      if (sameName(_items[i].name, name)) { _items.erase(_items.begin() + i); break; }
    save();
    _pageNo = 0;
  } else if (op == "reset") {
    loadDefaults();
    save();
    _pageNo = 0;
  } else {
    return false;
  }
  buildPage();
  return true;
}
