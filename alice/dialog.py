"""Разговорный навык «Дачный полив»: вопросы о грядках словами.

  «Алиса, спроси у Дачного полива, какая влажность сейчас»      → влажность всех включённых грядок
  «…какая влажность грядки 2» / «…влажность кабачков»   → одна грядка (по номеру или имени)
  «…что растёт на грядке 5» / «…что растёт на первой»   → имя грядки
  «…что где растёт»                                      → список всех грядок
"""
import re

import mapping

NUM_WORDS = {
    1: ("один", "одна", "первой", "первая", "первую", "первом", "перв"),
    2: ("два", "две", "второй", "вторая", "вторую", "втор"),
    3: ("три", "третьей", "третья", "третью", "трет"),
    4: ("четыре", "четвёртой", "четвертой", "четвертая", "четвёрт", "четверт"),
    5: ("пять", "пятой", "пятая", "пятую", "пят"),
    6: ("шесть", "шестой", "шестая", "шестую", "шест"),
    7: ("семь", "седьмой", "седьмая", "седьмую", "седьм"),
    8: ("восемь", "восьмой", "восьмая", "восьмую", "восьм"),
}
MODE_TEXT = {"off": "выключена", "on": "полив всегда включён", "auto": "автополив",
             "greenhouse": "автополив парник"}
HELP = ("Спросите, например: какая влажность сейчас, какая влажность грядки два, "
        "что растёт на грядке пять, идёт ли дождь. Чтобы узнать всё сразу, скажите «дай сводку по поливу».")
EXIT_PHRASE = re.compile(
    r"(?:алиса )?(?:спасибо )?(?:хватит|стоп|выход|выйди из навыка|до свидания|пока)(?: спасибо)?|"
    r"(?:алиса )?спасибо"
)


def _norm(text):
    return re.sub(r"[^а-яa-z0-9 ]", " ", text.lower().replace("ё", "е"))


def _stem(word):
    return word[:max(4, len(word) - 2)]   # «кабачков» ~ «кабачки»


def find_bed(text, status):
    """Номер грядки (1…8) из фразы: цифрой, словом («пятой») или именем («кабачков»)."""
    t = _norm(text)
    m = re.search(r"\b([1-8])\b", t)
    if m:
        return int(m.group(1))
    words = t.split()
    for ch, forms in NUM_WORDS.items():
        if any(w == f or (len(f) <= 6 and w.startswith(f)) for w in words for f in forms):
            return ch
    for ch in range(1, mapping.CHANNELS + 1):
        name_words = [_stem(w) for w in _norm(mapping.bed_name(status, ch)).split()
                      if len(w) > 2 and w not in ("грядка", "растение")]
        if name_words and all(any(w.startswith(n) for w in words) for n in name_words):
            return ch
    return None


def _hum(status, ch):
    value = status.get("humidity_%d" % ch)
    return int(value) if type(value) in (int, float) and 0 <= value <= 100 else None


def _watering(status, ch):
    valve = status.get("valve_%d" % ch)
    if valve in mapping.VALVE_OPEN:
        return True
    if valve in mapping.VALVE_CLOSED:
        return False
    return None


def _join(items):
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " и " + items[-1]


def _summary(status):
    opened, unknown, beds = [], [], []
    for ch in range(1, mapping.CHANNELS + 1):
        valve = status.get("valve_%d" % ch)
        if valve in mapping.VALVE_OPEN:
            opened.append(str(ch))
        elif valve not in mapping.VALVE_CLOSED:
            unknown.append(str(ch))
        humidity = status.get("humidity_%d" % ch)
        reading = ("%g %%" % humidity if type(humidity) in (int, float) and 0 <= humidity <= 100
                   else "нет показания влажности")
        mode = MODE_TEXT.get(status.get("mode_%d" % ch), "режим неизвестен")
        beds.append("%d. %s — %s, %s." % (ch, mapping.bed_name(status, ch), reading, mode))

    if opened:
        parts = ["По данным контроллера открыты клапаны грядок %s." % _join(opened)]
    elif unknown:
        parts = ["Открытых клапанов контроллер не подтвердил."]
    else:
        parts = ["По данным контроллера все клапаны грядок закрыты."]
    if unknown:
        parts.append("Положение клапанов грядок %s не определено." % _join(unknown))
    night = status.get("night")
    parts.append("Сейчас ночь." if night is True else "Сейчас день." if night is False else "Время суток неизвестно.")
    if type(status.get("rain")) is bool:
        parts.append("Идёт дождь." if status["rain"] else "Дождя нет.")
    else:
        parts.append("Нет показания датчика дождя.")
    if type(status.get("drain")) is bool:
        parts.append("Идёт дренаж." if status["drain"] else "Дренаж выключен.")
    for key, condition in (("run_on_night", "ночью"), ("run_on_rain", "в дождь")):
        if type(status.get(key)) is bool:
            parts.append("Автополив %s %s." % (condition, "разрешён" if status[key] else "запрещён"))
    raw_fault = status.get("fault")
    fault_names = {"rtc": "сбой часов", "sd": "ошибка карты памяти", "valves": "ошибка платы клапанов",
                   "filter_clog": "засор фильтра"}
    if (type(raw_fault) is int and 0 <= raw_fault < 16
            or isinstance(raw_fault, list) and all(isinstance(f, str) and f in fault_names for f in raw_fault)):
        active = mapping.faults(status)
        alarms = [label for key, label in fault_names.items() if key in active]
        parts.append("Контроллер сообщает об аварии — %s." % _join(alarms) if alarms else "Активных аварий нет.")
    else:
        parts.append("Нет данных об авариях.")
    return " ".join(parts + beds)


def _no_watering(status):
    """Ответ, когда ни один клапан не открыт: главная причина, затем что мешает (ночь, дождь)."""
    modes = [status.get("mode_%d" % c, "auto") for c in range(1, mapping.CHANNELS + 1)]
    pause = []
    if status.get("night") and not status.get("run_on_night"):
        pause.append("ночь")
    if status.get("rain") and not status.get("run_on_rain"):
        pause.append("идёт дождь")
    if all(m == "off" for m in modes):
        tail = " Сейчас к тому же %s." % _join(pause) if pause else ""
        return "Полив не идёт: все грядки выключены." + tail
    if pause:
        text = "Полив на паузе: сейчас %s." % _join(pause)
        if "идёт дождь" in pause and "ночь" not in pause and "greenhouse" in modes:
            text += " Грядки в парнике поливаются как обычно."
        return text
    return "По данным контроллера все клапаны грядок закрыты."


def _asks_watering(t):
    """«на каких грядках идёт полив», «что сейчас поливается», «где открыт кран»."""
    return ("ид" in t and "полив" in t) or "поливает" in t or "поливают" in t or "открыт" in t         or ("полив" in t and ("как" in t or "где" in t) and "грядк" in t)


def answer(text, status):
    t = _norm(text)
    if not t.strip() or "помощ" in t or "умеешь" in t:
        return "Я рассказываю о грядках полива. " + HELP
    # Имя навыка и имя карточки содержат «полив». Ищем конкретный вопрос,
    # чтобы «идёт ли полив в дождь» по-прежнему отвечал про грядки.
    subject = re.sub(r"\b(?:дачного полива|дачный полив)\b|"
                     r"^\s*(?:алиса\s+)?(?:капельный\s+полив|спроси\s+у\s+капельного\s+полива)\b",
                     "", t).replace("датчик дождя полива", "датчик дождя")
    if "полив" not in subject and "день" in subject and "ночь" in subject:
        night = status.get("night")
        return "Сейчас ночь." if night is True else "Сейчас день." if night is False else "Нет показания датчика освещённости."
    if "полив" not in subject and re.search(
            r"\b(?:(?:идет|есть)\s+(?:ли\s+)?(?:сейчас\s+)?дождь|дождь\s+(?:сейчас\s+)?идет|"
            r"что\s+(?:сейчас\s+)?показывает\s+датчик\s+дождя)\b", subject):
        rain = status.get("rain")
        if type(rain) is not bool:
            return "Сейчас у меня нет показаний датчика дождя."
        return "Идёт дождь." if rain else "Дождя нет."
    ch = find_bed(subject, status)
    if ch is None and (re.search(r"\b(?:статус\w*|сводк[ауи]|состояни[еяю])\b", subject)
                       or re.search(r"\bчто\s+с\s+контроллером\b", subject)
                       or re.search(r"\bкак\s+дела\s+(?:на|у)\s+всех\s+грядк", subject)):
        return _summary(status)
    humid = "влаж" in t or "сух" in t or "мокр" in t
    if not humid and _asks_watering(t):
        if ch:
            on = _watering(status, ch)
            if on is None:
                return "%s: положение клапана неизвестно." % mapping.bed_name(status, ch)
            return "%s: %s." % (mapping.bed_name(status, ch), "сейчас идёт полив" if on else "сейчас полива нет")
        names = [mapping.bed_name(status, c) for c in range(1, mapping.CHANNELS + 1) if _watering(status, c)]
        unknown = [mapping.bed_name(status, c) for c in range(1, mapping.CHANNELS + 1) if _watering(status, c) is None]
        parts = ["Сейчас поливаются: " + ", ".join(names) + "."] if names else []
        if unknown:
            parts.append("Положение клапанов неизвестно: " + ", ".join(unknown) + ".")
        return " ".join(parts) if parts else _no_watering(status)
    if not humid and ("раст" in t or "посаж" in t or "что на" in t):
        if ch:
            return "На грядке %d — %s." % (ch, mapping.bed_name(status, ch))
        return "Грядки: " + "; ".join("%d — %s" % (c, mapping.bed_name(status, c))
                                     for c in range(1, mapping.CHANNELS + 1)) + "."
    if humid or "полив" in t or ch:
        if ch:
            mode = status.get("mode_%d" % ch, "auto")
            tail = "" if mode in ("auto", "greenhouse") else ", %s" % MODE_TEXT.get(mode, mode)
            value = _hum(status, ch)
            reading = "нет показания влажности" if value is None else "влажность %d %%" % value
            return "%s, грядка %d: %s%s." % (mapping.bed_name(status, ch), ch, reading, tail)
        parts = []
        for c in range(1, mapping.CHANNELS + 1):
            off = status.get("mode_%d" % c, "auto") == "off"
            value = _hum(status, c)
            reading = "нет показания" if value is None else "%d %%" % value
            parts.append("%s %s%s" % (mapping.bed_name(status, c), reading, " (выключена)" if off else ""))
        return "Влажность сейчас: " + "; ".join(parts) + "."
    return "Не поняла вопрос. " + HELP


class Offline(Exception):
    """Контроллер не в сети: облако Tuya помнит только последние значения."""


OFFLINE = "Контроллер полива сейчас не в сети. Проверьте питание и Wi-Fi на даче."


def handle(req, status_fn):
    """Запрос Яндекс Диалогов → ответ. status_fn() читает DP контроллера (только когда нужен)."""
    r = req.get("request", {})
    text = r.get("original_utterance") or r.get("command") or ""
    new = req.get("session", {}).get("new", False)
    if new and "command" in r and not (r["command"] or "").strip():
        text = ""  # На запуске original_utterance может содержать только имя навыка.
    bye = EXIT_PHRASE.fullmatch(" ".join(_norm(text).split())) is not None
    if bye:
        out = "Хорошо, до связи!"
    else:
        try:
            status = status_fn()
            out = _summary(status) if new and not text.strip() else answer(text, status)
        except Offline:
            out = OFFLINE
        except Exception:   # облако Tuya или контроллер недоступны
            out = "Не получилось связаться с контроллером полива. Попробуйте позже."
    return {"version": req.get("version", "1.0"),
            "response": {"text": out, "end_session": bye}}
