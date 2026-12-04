"""Устройства контроллера в «Доме с Алисой» и перевод состояний Tuya ⇄ Яндекс.

Устройства:
  bed_1 … bed_8   кран: вкл = «Всегда вкл», выкл = «Выкл»; влажность
  bed_N_auto      выключатель «<имя> автополив»: вкл = Авто, выкл = Выкл
  bed_N_greenhouse  выключатель «<имя> в парнике»: вкл = Парник (поливает и в дождь), выкл = Выкл
  all             выключатель «Полив»: то же для всех грядок сразу (DP mode_all)
  all_auto, all_greenhouse  «Автополив» / «Полив в парнике» для всех грядок
  drain           выключатель «Дренаж»: включить = разовый пролив (команда drain), выключится сам
  status          датчик «Контроллер полива»: открыт ли хотя бы один клапан грядок
  rain_sensor     показания физического датчика дождя для отдельной карточки
"""

import json

CHANNELS = 8
FAULT_BITS = ["rtc", "sd", "valves", "filter_clog"]   # порядок битов DP fault (spec/dp.json)

ON_OFF = "devices.capabilities.on_off"
FLOAT = "devices.properties.float"
EVENT = "devices.properties.event"
VALVE_OPEN = ("open_hum", "forced_open")
VALVE_CLOSED = ("close_hum", "forced_close")
MEASUREMENTS = {"rain", "night"} | {"%s_%d" % (kind, ch) for ch in range(1, CHANNELS + 1)
                                    for kind in ("humidity", "valve")}


def without_measurements(state):
    return {key: value for key, value in state.items() if key not in MEASUREMENTS}


def tuya_readings(state, now):
    """Tuya хранит последнее значение DP даже после отключения датчика."""
    if faults(state).intersection(("rtc", "sd", "valves")):
        return without_measurements(state)
    info = state.get("sys_info", {})
    if isinstance(info, str):
        try:
            info = json.loads(info)
        except ValueError:
            return without_measurements(state)
    if not isinstance(info, dict) or not any(k in info for k in ("soil_mask", "sampled_at")):
        return state
    sampled, mask = info.get("sampled_at"), info.get("soil_mask")
    if (type(sampled) is not int or not -10 <= now - sampled <= 150
            or type(mask) is not int or not 0 <= mask <= 255):
        return without_measurements(state)
    result = state.copy()
    for ch in range(1, CHANNELS + 1):
        if not mask & (1 << (ch - 1)):
            result.pop("humidity_%d" % ch, None)
    return result
VALVE = "devices.types.openable.valve"   # иконка крана у всего, что пускает воду

# выключатели режимов: суффикс id → (режим Tuya, хвост имени)
MODE_SWITCHES = {"auto": ("auto", "автополив"), "greenhouse": ("greenhouse", "в парнике")}


def _split(device_id):
    """bed_3_auto → ("bed_3", "auto"); all_greenhouse → ("all", "greenhouse"); прочие → (id, None)."""
    for suffix in MODE_SWITCHES:
        if device_id.endswith("_" + suffix):
            return device_id[: -len(suffix) - 1], suffix
    return device_id, None


NAME_MAX = 25   # предел длины имени устройства в «Доме с Алисой»
ALL_NAMES = {"auto": "Автополив", "greenhouse": "Полив в парнике"}


def _switch_name(bed, tail):
    """«Кабачки автополив»; длинное имя грядки обрезается, чтобы влезть в 25 символов."""
    room = NAME_MAX - len(tail) - 1
    return "%s %s" % (bed[:room].rstrip(), tail)


MODE_CODES = {"bed_%d" % ch: "mode_%d" % ch for ch in range(1, CHANNELS + 1)}
MODE_CODES["all"] = "mode_all"


def bed_name(status, ch):
    name = (status.get("name_%d" % ch) or "").strip()
    return name or "Растение %d" % ch


def faults(status):
    v = status.get("fault", 0)
    if isinstance(v, list):
        return set(v)
    try:
        v = int(v)
    except (TypeError, ValueError):
        return set()
    return {name for i, name in enumerate(FAULT_BITS) if v & (1 << i)}


def _on_off():
    return {"type": ON_OFF, "retrievable": True, "reportable": True}


def _float(instance, unit):
    return {"type": FLOAT, "retrievable": True, "reportable": True,
            "parameters": {"instance": instance, "unit": unit}}


def _event(instance, events):
    return {"type": EVENT, "retrievable": True, "reportable": True,
            "parameters": {"instance": instance, "events": [{"value": e} for e in events]}}


def controller_card(name="Контроллер полива", room="Улица"):
    return {"id": "status", "name": name, "room": room, "type": "devices.types.sensor",
            "description": "Открыто — открыт хотя бы один клапан грядки. Закрыто — все восемь клапанов закрыты.",
            "properties": [_event("open", ["opened", "closed"])]}


def devices(status, room="Улица"):
    """Описание устройств для /user/devices."""
    out = []
    for ch in range(1, CHANNELS + 1):
        out.append({
            "id": "bed_%d" % ch,
            "name": bed_name(status, ch),
            "description": "Грядка %d" % ch,
            "room": room,
            "type": VALVE,
            "capabilities": [_on_off()],
            "properties": [_float("humidity", "unit.percent")],
        })
        for suffix, (_, tail) in MODE_SWITCHES.items():
            out.append({"id": "bed_%d_%s" % (ch, suffix), "name": _switch_name(bed_name(status, ch), tail),
                        "room": room, "type": VALVE, "capabilities": [_on_off()]})
    out.append({"id": "all", "name": "Полив", "room": room, "type": VALVE,
                "capabilities": [_on_off()]})
    for suffix, (_, tail) in MODE_SWITCHES.items():
        out.append({"id": "all_" + suffix, "name": ALL_NAMES[suffix], "room": room,
                    "type": VALVE, "capabilities": [_on_off()]})
    out.append({"id": "drain", "name": "Дренаж", "room": room, "type": VALVE,
                "capabilities": [_on_off()]})
    out.append(controller_card(room=room))
    out.append({"id": "rain_sensor", "name": "Датчик дождя полива", "room": room, "type": "devices.types.sensor",
                "description": "Открыто — датчик обнаружил дождь. Закрыто — датчик сухой.",
                "properties": [_event("open", ["opened", "closed"])]})
    return out


def _cap(ctype, instance, value):
    return {"type": ctype, "state": {"instance": instance, "value": value}}


def _prop(ptype, instance, value):
    return {"type": ptype, "state": {"instance": instance, "value": value}}


def _bed_mode(status, ch):
    return status.get("mode_%d" % ch, "auto")


def state(device_id, status):
    """Текущее состояние одного устройства (capabilities + properties)."""
    base, suffix = _split(device_id)
    if suffix:
        mode = MODE_SWITCHES[suffix][0]
        chans = range(1, CHANNELS + 1) if base == "all" else [int(base[4:])]
        return {"capabilities": [_cap(ON_OFF, "on", all(_bed_mode(status, ch) == mode for ch in chans))]}
    if device_id.startswith("bed_"):
        ch = int(device_id[4:])
        mode = _bed_mode(status, ch)
        reading = status.get("humidity_%d" % ch)
        if type(reading) not in (int, float) or not 0 <= reading <= 100:
            return {"error_code": "DEVICE_UNREACHABLE"}
        return {"capabilities": [_cap(ON_OFF, "on", mode != "off")],
                "properties": [_prop(FLOAT, "humidity", float(reading))]}
    if device_id == "all":
        modes = [_bed_mode(status, ch) for ch in range(1, CHANNELS + 1)]
        return {"capabilities": [_cap(ON_OFF, "on", any(m != "off" for m in modes))]}
    if device_id == "drain":
        return {"capabilities": [_cap(ON_OFF, "on", bool(status.get("drain")))]}
    if device_id == "status":
        valves = [status.get("valve_%d" % ch) for ch in range(1, CHANNELS + 1)]
        if all(valve is None for valve in valves):
            return {"error_code": "DEVICE_UNREACHABLE"}
        if any(valve in VALVE_OPEN for valve in valves):
            value = "opened"
        elif all(valve in VALVE_CLOSED for valve in valves):
            value = "closed"
        else:
            return {"properties": []}
        return {"properties": [_prop(EVENT, "open", value)]}
    if device_id == "rain_sensor":
        rain = status.get("rain")
        if type(rain) is not bool:
            return {"error_code": "DEVICE_UNREACHABLE"}
        return {"properties": [_prop(EVENT, "open", "opened" if rain else "closed")]}
    raise KeyError(device_id)


def commands(device_id, capability):
    """Действие Алисы → команды Tuya {code: value}."""
    ctype = capability["type"]
    state = capability["state"]
    value = state.get("value")
    if ctype != ON_OFF or state.get("instance") != "on" or type(value) is not bool:
        raise ValueError("недопустимое действие")
    base, suffix = _split(device_id)
    if base in MODE_CODES:
        mode = MODE_SWITCHES[suffix][0] if suffix else "on"
        return {MODE_CODES[base]: mode if value else "off"}
    if device_id == "drain":
        return {"command": "drain"} if value else {}   # выключается сам через 12 с
    raise ValueError("%s: действие %s не поддерживается" % (device_id, ctype))


def prepare_actions(requested):
    """Готовим ответ и команды целиком. Противоречивый пакет не имеет исполняемых команд."""
    results, actions = [], []
    modes = {}
    conflict = False
    for device_no, device in enumerate(requested, 1):
        caps = []
        results.append({"id": device["id"], "capabilities": caps})
        for cap_no, cap in enumerate(device["capabilities"], 1):
            target = {"instance": cap["state"]["instance"],
                      "action_result": {"status": "ERROR", "error_code": "INVALID_ACTION"}}
            caps.append({"type": cap["type"], "state": target})
            try:
                cmds = commands(device["id"], cap)
            except ValueError:
                continue
            actions.append(("%d/%d" % (device_no, cap_no), cmds, target))
            for dp, mode in cmds.items():
                if dp.startswith("mode_") and modes.setdefault(dp, mode) != mode:
                    conflict = True
    if conflict or ("mode_all" in modes and any(mode != modes["mode_all"] for mode in modes.values())):
        return results, []
    return results, actions
