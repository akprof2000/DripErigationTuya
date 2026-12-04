"""Прямой транспорт Алисы. Одна запись YDB на привязанный контроллер."""
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import mapping
from direct_store import get_store, send


OWNER = "owner"
FRESH_SECONDS = 150
ACTION_BUDGET = 2.1    # весь action, включая все устройства и получение ACK
COMMAND_TTL = 5
RECEIPT_TTL = 600
MAX_RECEIPTS = 256
RECENT_MESSAGES = 128
MAX_AVAILABILITY_EDGES = 128
PUSH_BATCH = 8
DEVICE_IDS = tuple(device["id"] for device in mapping.devices({}))
CATALOG_VERSION = 3  # карточка status теперь сообщает положение клапанов
CONTROLLER_CATALOG_VERSION = 4  # тот же датчик клапанов — единственная карточка
MODES = {"auto", "off", "on", "greenhouse"}
VALVES = {"init", "open_hum", "close_hum", "hyst", "forced_open", "forced_close"}
BOOL_FIELDS = ("rain", "night", "drain", "run_on_rain", "run_on_night")
NAME_FIELDS = tuple("name_%d" % ch for ch in range(1, mapping.CHANNELS + 1))


def enabled():
    mode = os.environ.get("ALICE_TRANSPORT", "tuya")
    if mode not in ("tuya", "direct"):
        raise ValueError("Неизвестный ALICE_TRANSPORT")
    return mode == "direct"


def valid_snapshot(raw, sampled_at=...):
    """Выбираем все поля обоих навыков; частичное сообщение не продлевает свежесть."""
    bool_fields = BOOL_FIELDS if sampled_at is not None else ("drain", "run_on_rain", "run_on_night")
    if not isinstance(raw, dict) or not all(type(raw.get(key)) is bool for key in bool_fields):
        raise ValueError("неполный снимок")
    if sampled_at is None and any(key in raw for key in mapping.MEASUREMENTS):
        raise ValueError("показания без времени опроса")
    result = {key: raw[key] for key in bool_fields}
    if raw.get("group_modes") is True:
        result["group_modes"] = True
    fault = raw.get("fault")
    if isinstance(fault, list) and all(isinstance(v, str) and v in mapping.FAULT_BITS for v in fault):
        fault = sum(1 << i for i, value in enumerate(mapping.FAULT_BITS) if value in fault)
    if type(fault) is not int or not 0 <= fault < 16:
        raise ValueError("некорректный fault")
    result["fault"] = fault
    for ch in range(1, mapping.CHANNELS + 1):
        mode, valve, humidity, name = ("%s_%d" % (dp, ch) for dp in ("mode", "valve", "humidity", "name"))
        if (raw.get(mode) not in MODES or (sampled_at is not None and raw.get(valve) not in VALVES)
                or (humidity not in raw and sampled_at is ...)
                or (humidity in raw and (type(raw[humidity]) is not int or not 0 <= raw[humidity] <= 100))
                or not isinstance(raw.get(name), str) or len(raw[name]) > 32
                or any(0xD800 <= ord(c) <= 0xDFFF for c in raw[name])):
            raise ValueError("некорректное состояние грядки")
        for key in (mode, valve, humidity, name):
            if key in raw:
                result[key] = raw[key]
        result[name] = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", raw[name]).split())
    return result


def fresh(row, now):
    return bool(row and row.get("connection") and row.get("state")
                and 0 <= now - row["seen_at"] <= FRESH_SECONDS)


def _queue_availability(row, now):
    if not enabled() or row.get("seen_at") is None:
        return False
    online = fresh(row, now)
    if row.get("availability_online") == online:
        return False
    edges = row.setdefault("availability_edges", [])
    if len(edges) >= MAX_AVAILABILITY_EDGES:
        # При длительном отказе callback сохраняем голову (может отправляться)
        # и последние переходы. Удаление пары сохраняет чередование статусов.
        del edges[1:3]
        row["availability_skipped"] = row.get("availability_skipped", 0) + 2
    if online:
        ts = row.get("changed_at", row["seen_at"])
    else:
        ts = row.get("disconnected_at", row["seen_at"] + FRESH_SECONDS)
    edges.append([online, min(ts, now)])
    row["availability_online"] = online
    return True


def snapshot():
    row = get_store().read(OWNER) or {}
    now = time.time()
    online = fresh(row, now)
    return {"online": online, "seen_at": row.get("seen_at"), "state": _current_state(row, now) if online else None}


def _current_state(row, now):
    state = row["state"]
    sample = row.get("sampled_at", row["seen_at"])
    if state["fault"] & 7 or sample is None or not -10 <= now - sample <= FRESH_SECONDS:
        return mapping.without_measurements(state)
    return state


def _card_names(state):
    if not state or not all(isinstance(state.get(key), str) for key in NAME_FIELDS):
        return None
    return {"name_%d" % ch: mapping.bed_name(state, ch)[:mapping.NAME_MAX].rstrip()
            for ch in range(1, mapping.CHANNELS + 1)}


def _remember_names(row, state):
    names = _card_names(state)
    if names and names != row.get("discovery_names"):
        row["discovery_names"] = names
        row["discovery_revision"] = row.get("discovery_revision", 0) + 1


def _timestamp(value):
    if isinstance(value, str) and not value.isdigit():
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("нужен часовой пояс")
        return parsed.timestamp()
    value = float(value)
    return value / 1000 if value >= 100000000000 else value


def _older_snapshot(row, seq, message_at, mid):
    previous_seq = row.get("state_seq")
    if previous_seq is not None:
        return seq is None or seq <= previous_seq
    last_at = row.get("message_at", row.get("seen_at", 0) if row.get("state") else 0)
    if message_at != last_at:
        return message_at < last_at
    last_id = row.get("last_message", "")
    # У старых клиентов нет seq. Десятичные счётчики сравнимы внутри
    # секунды; для непрозрачных id сохраняем порядок фиксации в YDB.
    return (seq is None and mid.isascii() and mid.isdecimal()
            and last_id.isascii() and last_id.isdecimal() and int(mid) <= int(last_id))


def ws_event(ctx, authorization, body):
    """Принимает метаданные только из requestContext интеграции Cloud Functions."""
    event = ctx.get("eventType")
    connection = ctx.get("connectionId")
    if not isinstance(connection, str) or not connection or len(connection) > 256:
        return 400, False
    now = time.time()
    if event == "CONNECT":
        token = os.environ.get("ALICE_DEVICE_TOKEN", "")
        if not token or not hmac.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
            return 401, False
        try:
            since = _timestamp(ctx.get("connectedAt") or ctx["requestTimeEpoch"])
            if not 0 < since <= now + 10:
                return 400, False
        except (KeyError, ValueError, TypeError, OverflowError):
            return 400, False

        def connect(row):
            row = row or {}
            if connection == row.get("connection"):
                return row, (200, False)
            if since <= row.get("connected_at", 0):
                return row, (409, False)
            # Сохраняем имена из строк предыдущей версии перед очисткой показаний.
            _remember_names(row, row.get("state"))
            row.update(connection=connection, connected_at=since, state=None, last_message="", disconnected_at=since,
                       recent_messages=[], message_at=0, state_seq=None)
            return row, (200, _queue_availability(row, now))

        return get_store().update(OWNER, connect)

    if event == "DISCONNECT":
        def disconnect(row):
            if row and row.get("connection") == connection:
                row["connection"] = None
                row["disconnected_at"] = now
                _queue_availability(row, now)
                return row, (200, True)
            return row, (200, False)
        return get_store().update(OWNER, disconnect)

    if event != "MESSAGE":
        return 400, False
    try:
        if len(body) > 16384:
            raise ValueError()
        frame = json.loads(body)
        if not isinstance(frame, dict) or type(frame.get("v")) is not int or frame["v"] != 1:
            raise ValueError()
        kind = frame["type"]
        if kind == "state":
            seq = frame.get("seq")
            if "seq" in frame and (type(seq) is not int or not 1 <= seq <= 2**31 - 1):
                raise ValueError()
            sampled_at = frame.get("sampled_at", ...)
            if sampled_at is not ... and sampled_at is not None and (type(sampled_at) is not int or sampled_at <= 0):
                raise ValueError()
            status = valid_snapshot(frame["state"], sampled_at)
            mid = ctx["messageId"]
            if type(mid) is int and 0 <= mid < 2**128:
                mid = str(mid)
            message_at = _timestamp(ctx["requestTimeEpoch"])
            if not isinstance(mid, str) or not mid or len(mid) > 256 or not 0 < message_at <= now + 10:
                raise ValueError()
            seen = min(now, message_at)
            if sampled_at is ...:
                sampled_at = seen  # 1.1.13 не передавала время опроса
            elif sampled_at is not None and sampled_at > seen + 10:
                sampled_at = None
                status = mapping.without_measurements(status)
        elif kind == "ack":
            ident = frame["id"]
            if not isinstance(ident, str) or not re.fullmatch(r"[a-z0-9]{32}", ident) or type(frame.get("ok")) is not bool:
                raise ValueError()
        else:
            raise ValueError()
    except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
        return 400, False

    def receive(row):
        if not row:
            return row, (403, False)
        if kind == "state":
            if row.get("connection") != connection:
                return row, (403, False)
            recent = row.get("recent_messages", [row.get("last_message", "")])
            if mid in recent or _older_snapshot(row, seq, message_at, mid):
                return row, (200, False)
            _queue_availability(row, now)
            changed = not fresh(row, now) or row.get("state") != status
            _remember_names(row, status)
            row.update(state=status, seen_at=seen, sampled_at=sampled_at, last_message=mid, message_at=message_at, state_seq=seq,
                       recent_messages=(recent + [mid])[-RECENT_MESSAGES:])
            row.pop("disconnected_at", None)
            if changed:
                row["changed_at"] = seen
            _queue_availability(row, now)
            return row, (200, changed)
        receipt = row.get("receipts", {}).get(ident)
        if not receipt or receipt["retain_until"] <= now:
            return row, (409, False)
        if receipt["connection"] != connection:
            return row, (403, False)
        result = "done" if frame["ok"] else "rejected"
        if receipt["status"] not in ("pending", result):
            return row, (409, False)
        receipt["status"] = result
        return row, (200, False)

    return get_store().update(OWNER, receive)


def _catalog_version():
    return CONTROLLER_CATALOG_VERSION if os.getenv("ALICE_HOME_CONTROLLER_ONLY") == "1" else CATALOG_VERSION


def _published_ids(version):
    return ("status",) if version == CONTROLLER_CATALOG_VERSION else DEVICE_IDS


def devices():
    if _catalog_version() == CONTROLLER_CATALOG_VERSION:
        return [dict(mapping.controller_card("Капельный полив"), status_info={"reportable": True})]
    row = get_store().read(OWNER) or {}
    names = _card_names(row.get("state")) or row.get("discovery_names")
    if not names:
        raise LookupError("пока нет снимка с именами грядок")
    return [dict(d, status_info={"reportable": True}) for d in mapping.devices(names)]


def query(requested):
    published = _published_ids(_catalog_version())
    try:
        state = snapshot()["state"]
    except Exception:
        state = None
    result = []
    for item in requested:
        device = item["id"]
        if device not in published:
            result.append({"id": device, "error_code": "DEVICE_NOT_FOUND"})
        elif state is None:
            result.append({"id": device, "error_code": "DEVICE_UNREACHABLE"})
        else:
            result.append(dict(id=device, **mapping.state(device, state)))
    return result


def _result(code=None):
    return {"status": "ERROR", "error_code": code} if code else {"status": "DONE"}


def _log_failure(phase, error):
    cause = error.__cause__
    code = getattr(cause or error, "code", None)
    status = " http=%d" % code if type(code) is int and 100 <= code <= 599 else ""
    print("direct action phase=%s error=%s%s" % (phase, type(error).__name__, status))


def action(rid, requested, deadline):
    if _catalog_version() == CONTROLLER_CATALOG_VERSION:
        # Единственная доступная карточка — датчик без управляющих функций.
        return [{"id": d["id"], "action_result": _result("INVALID_ACTION" if d["id"] == "status" else "DEVICE_NOT_FOUND")}
                for d in requested]
    return _action(rid, requested, deadline, os.environ.get("ALICE_DIRECT_CONTROL") == "1")


def dialog_control_enabled():
    return enabled() and os.environ.get("ALICE_DIALOG_CONTROL") == "1"


def dialog_action(rid, requested, deadline, expected_names):
    return _action(rid, requested, deadline, dialog_control_enabled(), expected_names)


def _group_command(actions):
    """Один режим для нескольких отдельных грядок. Бит 0 соответствует грядке 1."""
    if len(actions) < 2:
        return None
    mask = 0
    group_mode = None
    for _, commands, _ in actions:
        if len(commands) != 1:
            return None
        dp, mode = next(iter(commands.items()))
        if not re.fullmatch(r"mode_[1-8]", dp) or (group_mode is not None and mode != group_mode):
            return None
        group_mode = mode
        mask |= 1 << (int(dp[5:]) - 1)
    return {"mode_group": {"mask": mask, "mode": group_mode}}


def _action(rid, requested, deadline, enabled_control, expected_names=None):
    """Резервируем все id одним коммитом до отправки; неопределённый результат не повторяем."""
    results, actions = mapping.prepare_actions(requested)
    individual = {}
    for position, commands, target in actions:
        if not enabled_control:
            target["action_result"] = _result("REMOTE_CONTROL_DISABLED")
        elif rid and len(rid) <= 256:
            # Сохраняем id квитанции при повторе, в том числе для запросов предыдущей версии.
            ident = hashlib.sha256(("%s/%s" % (rid, position)).encode()).hexdigest()[:32]
            individual[ident] = (commands, [target])
    if not individual:
        return results

    now = time.time()
    request_key = hashlib.sha256(rid.encode()).hexdigest()[:32]
    encoded = json.dumps(requested, sort_keys=True, separators=(",", ":")).encode()
    fingerprint = hashlib.sha256(encoded).hexdigest()[:32]
    group = _group_command(actions)
    grouped = {}
    if group:
        ident = hashlib.sha256(("%s/group" % rid).encode()).hexdigest()[:32]
        grouped[ident] = (group, [target for _, _, target in actions])

    def reserve(row):
        row = row or {}
        receipts = {k: r for k, r in row.get("receipts", {}).items() if r["retain_until"] > now}
        current_state = row.get("state") or {}
        # При повторе продолжаем исходный протокол даже после обновления или отката платы.
        plans = individual
        if grouped and (grouped.keys() & receipts.keys() or
                        (current_state.get("group_modes") is True and individual.keys().isdisjoint(receipts))):
            plans = grouped
        if any(r.get("request_key") == request_key and r.get("fingerprint") != fingerprint
               for r in receipts.values()):
            return row, (None, dict.fromkeys(plans, "invalid"))
        if expected_names is not None and any(ident not in receipts for ident in plans):
            # Голосовая команда называет растения. Проверяем, что между распознаванием
            # и резервированием плата не сообщила о переименовании грядок.
            if any(current_state.get(key) != value for key, value in expected_names.items()):
                return row, (None, dict.fromkeys(plans, "invalid"))
            if len(receipts.keys() | plans.keys()) > MAX_RECEIPTS:
                return row, (None, dict.fromkeys(plans, "offline"))
        work = {}
        for ident, (commands, _) in plans.items():
            old = receipts.get(ident)
            if old:
                status = old["status"]
                if old["commands"] != commands:
                    status = "invalid"
                elif status == "pending" and old["expires_at"] < now:
                    status = "unknown"
            elif not fresh(row, now):
                status = "offline"
            elif not commands:  # Дренаж выключается автоматически, остановить активный пролив нельзя.
                status = "rejected"
            elif len(receipts) >= MAX_RECEIPTS:
                status = "offline"
            else:
                receipts[ident] = {"commands": commands, "connection": row["connection"], "status": "pending",
                                   "request_key": request_key, "fingerprint": fingerprint,
                                   "expires_at": int(now) + COMMAND_TTL, "retain_until": int(now) + RECEIPT_TTL}
                status = "send"
            work[ident] = status
        row["receipts"] = receipts
        return row, (row.get("connection"), work)

    pending = set()
    statuses = {}
    plans = individual
    phase = "reserve"
    try:
        store = get_store()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        connection, statuses = store.update(OWNER, reserve, timeout=remaining)
        if grouped.keys() & statuses.keys():
            plans = grouped
        pending = {ident for ident, status in statuses.items() if status in ("send", "pending")}
        to_send = [ident for ident, status in statuses.items() if status == "send"]

        def deliver(ident):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            frame = {"v": 1, "type": "command", "id": ident, "expires_at": int(now) + COMMAND_TTL,
                     "commands": plans[ident][0]}
            try:
                return send(connection, frame, timeout=min(1.0, remaining))
            except Exception as error:
                # Запрос мог дойти до платы. Ответ определяет только ACK.
                _log_failure("send", error)
                return None

        if expected_names is not None and len(to_send) > 1:
            # При исключениях у каждой грядки свой DP и ACK. Кадры независимы,
            # а вся группа (до семи) помещается в очередь ESP32 из восьми мест.
            with ThreadPoolExecutor(max_workers=min(4, len(to_send))) as pool:
                deliveries = list(pool.map(deliver, to_send))
            closed = any(result is False for result in deliveries)
        else:
            closed = any(deliver(ident) is False for ident in to_send)
        if closed:
            print("direct action phase=send result=connection_closed")
            phase = "disconnect"
            def disconnect(row):
                if row and row.get("connection") == connection:
                    row["connection"] = None
                    row["disconnected_at"] = now
                    _queue_availability(row, now)
                return row, None
            remaining = deadline - time.monotonic()
            if remaining > 0:
                store.update(OWNER, disconnect, timeout=remaining)
        phase = "read"
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            receipts = (store.read(OWNER, timeout=remaining) or {}).get("receipts", {})
            for ident in tuple(pending):
                status = receipts.get(ident, {}).get("status")
                if status in ("done", "rejected"):
                    statuses[ident] = status
                    pending.remove(ident)
            if closed:
                break
            if pending:
                time.sleep(max(0, min(0.09, deadline - time.monotonic())))
        if pending and not closed:
            print("direct action phase=ack result=timeout")
    except Exception as error:
        # Сбой хранилища также оставляет результат неопределённым.
        _log_failure(phase, error)
    for ident, (_, targets) in plans.items():
        status = statuses.get(ident)
        if status == "done":
            result = _result()
        elif status in ("rejected", "invalid"):
            result = _result("INVALID_ACTION")
        else:
            result = _result("DEVICE_UNREACHABLE")
        for target in targets:
            target["action_result"] = result
    return results


def _device_delta(previous, current):
    changed = {"id": current["id"]}
    if previous.get("status") != current["status"]:
        changed["status"] = current["status"]
    for key in ("capabilities", "properties"):
        values = [v for v in current.get(key, []) if v not in previous.get(key, [])]
        if values:
            changed[key] = values
    return changed if len(changed) > 1 else None


def _push_one(store, callback):
    now = time.time()
    ticket = uuid.uuid4().hex
    version = _catalog_version()

    def claim(row):
        if not row or row.get("seen_at") is None:
            return row, None
        _queue_availability(row, now)
        sent = row.get("discovery_sent", {})
        same_skill = sent.get("skill_id") == os.getenv("YANDEX_SKILL_ID")
        same_catalog = same_skill and sent.get("catalog_version") == version
        if row.get("push_until", 0) > now or row.get("discovery_switch_pending"):
            return row, None
        if CONTROLLER_CATALOG_VERSION in (version, sent.get("catalog_version")) and not same_catalog:
            return row, None
        previous = row.get("pushed", {})
        edges = row["availability_edges"]
        if edges:
            online, ts = edges[0]
        else:
            online = fresh(row, now)
            ts = row.get("changed_at", row["seen_at"])
        # Исторический переход сообщает только доступность. Значения датчиков
        # прикладываем лишь к актуальному online, когда очередь уже догнана.
        state = _current_state(row, now) if online and len(edges) <= 1 and fresh(row, now) else None
        current = {}
        delta = []
        rain_discovered = same_skill and sent.get("catalog_version", 0) >= 2
        for device in _published_ids(version):
            if device == "rain_sensor" and not rain_discovered:
                continue
            if device == "status" and not same_catalog:
                # Пока Яндекс знает старый каталог, его сценарии трактуют open как дождь.
                if device in previous:
                    current[device] = previous[device]
                continue
            values = mapping.state(device, state) if state else {}
            if values.get("error_code") == "DEVICE_UNREACHABLE":
                current[device] = {"id": device, "status": "offline"}
            else:
                current[device] = dict(id=device, status="online" if online else "offline", **values)
            prior = previous.get(device, {})
            if (device == "status" and any(p["state"]["instance"] != "open" for p in prior.get("properties", []))):
                # Инициализируем исправленную карточку даже при том же положении контакта.
                prior = {}
            changed = _device_delta(prior, current[device])
            if device == "status" and current[device].get("properties") == [] and prior.get("properties"):
                changed = {"id": device, "status": current[device]["status"]}
            if changed:
                delta.append(changed)
        if not delta:
            if edges:
                edges.pop(0)
                return row, False
            return row, None
        row.update(push_owner=ticket, push_until=now + 20)
        return row, (current, delta, min(now, ts), bool(edges))

    job = store.update(OWNER, claim)
    if job is None or job is False:
        return job
    current, delta, ts, has_edge = job
    accepted = False
    try:
        callback(delta, ts)
        accepted = True
    finally:
        def finish(row):
            if row and row.get("push_owner") == ticket:
                row.pop("push_owner")
                row.pop("push_until")
                if accepted:
                    row["pushed"] = current
                    if has_edge:
                        row["availability_edges"].pop(0)
            return row, None
        store.update(OWNER, finish)
    return True


def push(callback):
    """Отправляем переходы последовательно. При сбое таймер продолжит с головы очереди."""
    store = get_store()
    sent = False
    deadline = time.monotonic() + 4
    for _ in range(PUSH_BATCH):
        progress = _push_one(store, callback)
        if progress is None:
            break
        sent = sent or progress
        if time.monotonic() >= deadline:
            break
    return "sent" if sent else "unchanged"


def push_discovery(callback, skill_id, timer_event):
    """Подтверждаем только ту версию каталога и имён, для которой Яндекс принял уведомление."""
    store = get_store()
    ticket = uuid.uuid4().hex
    now = time.time()
    version = _catalog_version()

    def claim(row):
        if not row or row.get("discovery_until", 0) > now:
            return row, None
        notice = {"skill_id": skill_id, "catalog_version": version}
        if version == CATALOG_VERSION:
            _remember_names(row, row.get("state"))
            if not row.get("discovery_names"):
                return row, None
            notice.update(names=row["discovery_names"], revision=row["discovery_revision"])
        sent = row.get("discovery_sent", {})
        if not row.get("discovery_switch_pending") and all(sent.get(key) == value for key, value in notice.items()):
            return row, None
        if CONTROLLER_CATALOG_VERSION in (version, sent.get("catalog_version")):
            if row.get("push_until", 0) > now:
                return row, None
            # Яндекс мог принять discovery, даже если ответ до нас не дошёл.
            # До подтверждения текущего каталога сохраняем очередь доступности.
            row["discovery_switch_pending"] = True
        row.update(discovery_owner=ticket, discovery_until=now + 30)
        return row, notice

    notice = store.update(OWNER, claim)
    if notice is None:
        return False
    accepted_at = None
    try:
        callback(now)
        accepted_at = time.time()
    finally:
        def finish(row):
            if row and row.get("discovery_owner") == ticket:
                del row["discovery_owner"], row["discovery_until"]
                if accepted_at is not None:
                    row["discovery_sent"] = dict(notice, accepted_at=accepted_at, **timer_event)
                    if row.pop("discovery_switch_pending", False):
                        row.pop("pushed", None)
                        row.pop("push_owner", None)
                        row.pop("push_until", None)
            return row, None
        store.update(OWNER, finish)
    return True
