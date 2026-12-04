"""Управляющие реплики разговорного навыка для одного привязанного контроллера."""
import hashlib
import re
import time

import direct
import mapping


# Имена берём из снимка. Падежи сопоставляем целиком, без поиска по префиксу.
CROP_FORMS = {
    line.split()[0]: line.split() for line in (
        "огурцы огурцов огурцам огурцами огурцах",
        "томаты томатов томатам томатами томатах",
        "помидоры помидоров помидорам помидорами помидорах",
        "перцы перцев перцам перцами перцах",
        "кабачки кабачков кабачкам кабачками кабачках",
        "баклажаны баклажанов баклажанам баклажанами баклажанах",
        "перец перца перцу перцем перце перцев перцами перцах",
        "картофель картофеля картофелю картофелем картофеле",
        "морковь моркови морковью", "зелень зелени зеленью", "фасоль фасоли фасолью",
        "гортензии гортензий гортензиям гортензиями гортензиях",
        "розы роз розам розами розах", "цветы цветов цветам цветами цветах",
        "пионы пионов пионам пионами пионах", "флоксы флоксов флоксам флоксами флоксах",
        "патиссоны патиссонов патиссонам патиссонами патиссонах",
        "сельдерей сельдерея сельдерею сельдереем сельдерее",
        "щавель щавеля щавелю щавелем щавеле", "жимолость жимолости жимолостью",
    )
}
NUMBERS = ("один одна первой первую первая", "два две второй вторую вторая",
           "три третьей третью третья", "четыре четвертой четвертую четвертая",
           "пять пятой пятую пятая", "шесть шестой шестую шестая",
           "семь седьмой седьмую седьмая", "восемь восьмой восьмую восьмая")
ALL = {"везде", "на всех грядках", "на все грядки", "для всех грядок", "все грядки"}
GLOBAL_MODES = {"автополив": "auto", "автополив парник": "greenhouse",
                "автопалив парник": "greenhouse", "автополив в парнике": "greenhouse"}
MODES = {**GLOBAL_MODES, "полив": "on", "режим парник": "greenhouse",
         "режим парника": "greenhouse", "полив в парнике": "greenhouse"}
MODE_NAMES = {"on": "постоянный полив", "off": "выключено", "auto": "автополив",
              "greenhouse": "автополив парник"}
VERBS = r"(?:включи|выключи|отключи)"
MODE_PATTERN = "|".join(re.escape(subject) for subject in sorted(MODES, key=len, reverse=True))
COMMAND = re.compile(rf"({VERBS}) ({MODE_PATTERN})(?: (.+))?")
AUTOWATER = r"(?:автополив|автопалив парник)"
INF_AUTOWATER = re.compile(rf"^(включи|выключи)ть (?={AUTOWATER}\b)")
SYNTAX = "Скажите, например, «включи автополив» для всех грядок или «включи автополив на огурцах»."
SKILL_NAME = r'[«"]?(?:дачный|капельный) полив[»"]?'
ACTIVATION = re.compile(
    rf'^(?:алиса[, ]+)?(?:(?:попроси|скажи) (?:навык )?{SKILL_NAME}'
    rf'|(?:спроси|узнай) у (?:навыка {SKILL_NAME}|(?:дачного|капельного) полива))[, :]+',
)


def _normalize(text):
    return " ".join(text.lower().replace("ё", "е").split()) if isinstance(text, str) else ""


def _utterance(text):
    text = _normalize(text).rstrip(".!").strip()
    text = re.sub(r",\s*кроме\b", " кроме", text)
    text, activated = ACTIVATION.subn("", text, count=1)
    return text if activated else re.sub(r"^алиса[, ]+", "", text, count=1)


def _forms(name):
    if name in CROP_FORMS:
        return CROP_FORMS[name]
    if " " in name or "-" in name:
        if name == "цветная капуста":
            return (name, "цветной капусты", "цветной капусте", "цветной капустой", "цветную капусту")
        if name == "лук-порей":
            return (name, "лука-порея", "луке-порее", "луком-пореем")
        return (name,)
    if name.endswith("а"):
        ending = "и" if name[-2:-1] in ("г", "к", "х", "ж", "ч", "ш", "щ") else "ы"
        return (name, *(name[:-1] + suffix for suffix in (ending, "е", "у", "ой")))
    if name.endswith("я"):
        return (name, *(name[:-1] + suffix for suffix in ("и", "е", "ю", "ей")))
    if re.fullmatch(r"[а-я]+[бвгджзклмнпрстфхцчшщ]", name):
        return (name, *(name + suffix for suffix in ("а", "у", "е", "ом")))
    return (name,)


def _bed(label, state):
    label = re.sub(r"^(?:на|для|со?) ", "", label)
    label = re.sub(r"^(?:грядка|грядку|грядки|грядке) со? ", "", label)
    words = label.split()
    if len(words) >= 2 and words[0] in ("грядка", "грядку", "грядки", "грядке"):
        number = " ".join(words[1:]).removeprefix("номер ")
    elif len(words) == 2 and words[-1] in ("грядке", "грядки", "грядку"):
        number = words[0]
    else:
        number = None
    if number is not None:
        for ch, aliases in enumerate(NUMBERS, 1):
            if number == str(ch) or number in aliases.split():
                return ch
    matches = [ch for ch in range(1, mapping.CHANNELS + 1)
               if label in _forms(_normalize(mapping.bed_name(state, ch)))]
    if len(matches) != 1:
        raise ValueError("Уточните название или номер грядки. Команда не отправлена.")
    return matches[0]


def plan(text, state):
    if text in ("выключи полив", "выключи везде"):
        return "off", [0]
    match = COMMAND.fullmatch(text)
    if not match:
        raise ValueError(SYNTAX)
    verb, subject, target = match.groups()
    mode = MODES[subject] if verb == "включи" else "off"
    if target is None:
        if subject in GLOBAL_MODES and verb != "отключи":
            return mode, [0]
        raise ValueError(SYNTAX)
    if re.search(r"\b(?:не|без|если|до|через|пока|потом|затем|завтра|сегодня|секунд\w*|минут\w*|"
                 r"час(?:а|ов)?|дней|включи(?:ть)?|выключи(?:ть)?|отключи)\b", target):
        raise ValueError("Команда не отправлена. Я могу переключить режим сейчас без таймера и условий.")
    if verb == "включи" and subject in GLOBAL_MODES and (target == "кроме" or target.startswith("кроме ")):
        target = "на всех грядках " + target
    group, sep, exceptions = target.partition(" кроме")
    if sep:
        group = group.removesuffix(",")
        if group not in ALL or not exceptions.startswith(" ") or not exceptions.strip():
            raise ValueError("Повторите всю команду и назовите грядки после слова «кроме».")
        except_labels = re.split(r"\s*,\s*|\s+и\s+", exceptions.strip())
        excluded = {_bed(label, state) for label in except_labels}
        channels = [ch for ch in range(1, mapping.CHANNELS + 1) if ch not in excluded]
        if not channels:
            raise ValueError("Исключены все грядки. Команда не отправлена.")
    elif group in ALL:
        channels = [0]  # встроенный DP mode_all, один кадр
    else:
        channels = [_bed(target, state)]
    return mode, channels


def _devices(mode, channels):
    suffix = {"auto": "_auto", "greenhouse": "_greenhouse"}.get(mode, "")
    return [{"id": ("bed_%d" % ch if ch else "all") + suffix,
             "capabilities": [{"type": mapping.ON_OFF, "state": {"instance": "on", "value": mode != "off"}}]}
            for ch in channels]


def _result(mode, channels, results):
    done = []
    missing = []
    for ch, result in zip(channels, results):
        status = result["capabilities"][0]["state"]["action_result"]["status"]
        (done if status == "DONE" else missing).append(str(ch) if ch else "все грядки")
    if not done:
        return "Контроллер не подтвердил переключение режима. Проверьте состояние грядок."
    answer = "Контроллер подтвердил режим «%s». Грядки: %s." % (MODE_NAMES[mode], ", ".join(done))
    if missing:
        answer += " Нет подтверждения для грядок: " + ", ".join(missing) + "."
    return answer


def handle(req, enabled, authorized):
    """None передаёт обычный вопрос обработчику чтения. Команду из прошлой реплики не сохраняем."""
    session = req.get("session", {})
    version = req.get("version", "1.0")

    def reply(text):
        return {"version": version, "response": {"text": text, "end_session": False}}

    if "account_linking_complete_event" in req:
        return reply("Повторите команду для управления поливом.")
    request = req.get("request", {})
    if session.get("new") and request.get("command") == "":
        return None
    original = _utterance(request.get("original_utterance"))
    command = _utterance(request.get("command"))
    if not any(re.search(rf"\b(?:(?:включить|выключить) {AUTOWATER}|включи|выключи|отключи|"
                         r"включай|выключай|отключай)\b", t) for t in (original, command)):
        return None
    parsed_command = INF_AUTOWATER.sub(r"\1 ", command, count=1)
    if (request.get("type") != "SimpleUtterance" or "payload" in request or not re.match(VERBS + " ", parsed_command)
            or command != original or "?" in command):
        return reply("Команда не отправлена. Для переключения режима произнесите команду целиком.")
    if not enabled:
        return reply("Голосовое управление поливом выключено.")
    if not authorized:
        if "account_linking" in (req.get("meta", {}).get("interfaces") or {}):
            return {"version": version, "start_account_linking": {}}
        return reply("Для управления откройте навык «Дачный полив» в приложении Яндекс, "
                     "повторите команду и нажмите «Авторизоваться».")
    sid, mid = session.get("session_id"), session.get("message_id")
    if not isinstance(sid, str) or not 0 < len(sid) <= 128 or type(mid) is not int or not 0 <= mid < 2**31:
        return reply("Не удалось распознать запрос. Команда не отправлена.")
    rid = "dialog:" + hashlib.sha256(("%s/%d" % (sid, mid)).encode()).hexdigest()
    deadline = time.monotonic() + direct.ACTION_BUDGET
    try:
        state = direct.snapshot()["state"]
        if state is None:
            return reply("Контроллер полива сейчас не в сети. Команда не отправлена.")
        try:
            mode, channels = plan(parsed_command, state)
        except ValueError as error:
            return reply(str(error))
        names = {key: state[key] for key in direct.NAME_FIELDS}
        results = direct.dialog_action(rid, _devices(mode, channels), deadline, names)
        return reply(_result(mode, channels, results))
    except Exception:
        return reply("Не удалось получить подтверждение контроллера. Проверьте состояние грядок.")
