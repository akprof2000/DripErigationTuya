#!/usr/bin/env python3
"""Диагностика отдельного стенда Алисы с собственными шлюзом, YDB и секретами.

Python 3.10+, зависимость: python -m pip install 'websockets>=15,<18'.
Запуск: python tools/test_direct_stage.py --host <шлюз> --config <локальный JSON> --simulate-device
В JSON вне репозитория нужны ALICE_STAGE_HOST (адрес этого шлюза), ALICE_DEVICE_TOKEN,
ALICE_DIALOG_TOKEN, ALICE_SECRET, ALICE_CLIENT_ID, ALICE_CLIENT_SECRET и ALICE_PASSWORD.
На стенде нужен ALICE_TRANSPORT=direct. Для ALICE_DIRECT_CONTROL=0 добавьте --read-only.
Обычный запуск проверяет ALICE_DIRECT_CONTROL=1. Плату к стенду не подключать.
"""

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import re
import sys
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
STATUS_PATH = "/device/v1/status"
DEVICES_PATH = "/v1.0/user/devices"
HTTP_TIMEOUT = 8
STATE_TIMEOUT = 12
BED = "bed_1"
ON_OFF = "devices.capabilities.on_off"
CONFIG_KEYS = (
    "ALICE_STAGE_HOST", "ALICE_DEVICE_TOKEN", "ALICE_DIALOG_TOKEN", "ALICE_SECRET",
    "ALICE_CLIENT_ID", "ALICE_CLIENT_SECRET", "ALICE_PASSWORD",
)


class CheckFailed(Exception):
    """Сообщение, пригодное для вывода без исходных ответов и URL."""


def require(condition, message):
    if not condition:
        raise CheckFailed(message)


def stage_host(value):
    host = value.lower().removeprefix("https://").removesuffix("/")
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    require(re.fullmatch(rf"(?:{label}\.){{1,2}}apigw\.yandexcloud\.net", host),
            "Нужен адрес отдельного шлюза *.apigw.yandexcloud.net без порта и пути")
    return host


def load_config(path, host):
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise CheckFailed("Не удалось прочитать локальный JSON с настройками стенда") from exc
    require(isinstance(config, dict), "Настройки стенда должны быть JSON-объектом")
    for key in CONFIG_KEYS:
        require(isinstance(config.get(key), str) and config[key].strip(), f"Не задан {key}")
    require(stage_host(config["ALICE_STAGE_HOST"]) == host, "--host не совпадает с ALICE_STAGE_HOST")
    for key in ("ALICE_DEVICE_TOKEN", "ALICE_DIALOG_TOKEN"):
        require(re.fullmatch(r"[A-Za-z0-9._~-]+", config[key]), f"Недопустимые символы в {key}")
    require(config["ALICE_DEVICE_TOKEN"] != config["ALICE_DIALOG_TOKEN"],
            "Для WebSocket и разговорного навыка нужны разные токены")
    return config


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class StageHTTP:
    def __init__(self, host):
        self.url = f"https://{host}"
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, label, path, *, token=None, payload=None, form=None, expected=200):
        headers = {"X-Request-Id": uuid.uuid4().hex}
        data = None
        if token:
            headers["Authorization"] = "Bearer " + token
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode()
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            data = urlencode(form).encode()
        request = Request(self.url + path, data, headers)
        try:
            response = self.opener.open(request, timeout=HTTP_TIMEOUT)
        except HTTPError as exc:
            response = exc
        except OSError as exc:
            raise CheckFailed(f"{label} — ошибка HTTPS ({type(exc).__name__})") from exc
        with response:
            require(response.code == expected, f"{label} — HTTP {response.code}, ожидался {expected}")
            if expected == 302:
                return response.headers.get("Location", "")
            if expected != 200:
                return None
            try:
                raw = response.read(262145)
                require(len(raw) <= 262144, f"{label} — слишком большой ответ")
                obj = json.loads(raw)
            except (OSError, ValueError) as exc:
                raise CheckFailed(f"{label} — не удалось прочитать JSON-ответ") from exc
            require(isinstance(obj, dict), f"{label} — ожидался JSON-объект")
            return obj


def oauth(http, config):
    redirect = "https://social.yandex.net/stage-smoke"
    nonce = uuid.uuid4().hex
    location = http.request("OAuth authorize", "/oauth/authorize", expected=302, form={
        "client_id": config["ALICE_CLIENT_ID"], "password": config["ALICE_PASSWORD"],
        "redirect_uri": redirect, "response_type": "code", "state": nonce,
    })
    target = urlsplit(location)
    query = parse_qs(target.query)
    require(target._replace(query="").geturl() == redirect and query.get("state") == [nonce]
            and len(query.get("code", [])) == 1, "OAuth authorize — неожиданные параметры ответа")
    issued = http.request("OAuth token", "/oauth/token", form={
        "grant_type": "authorization_code", "code": query["code"][0],
        "client_id": config["ALICE_CLIENT_ID"], "client_secret": config["ALICE_CLIENT_SECRET"],
    })
    token = issued.get("access_token", "")
    require(isinstance(token, str) and re.fullmatch(r"[\w-]+\.[a-f0-9]{64}", token, re.ASCII),
            "OAuth token — отсутствует токен ожидаемого формата")
    encoded, signature = token.split(".")
    body = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    expected = hmac.new(config["ALICE_SECRET"].encode(), body, hashlib.sha256).hexdigest()
    require(hmac.compare_digest(signature, expected), "OAuth token — подпись не совпадает с ALICE_SECRET")
    return token


def emulator():
    sys.path[:0] = [str(ROOT / "alice"), str(ROOT / "mpy" / "lib"), str(ROOT)]
    from direct import valid_snapshot
    from device import Device
    from emulator.world import ADC_DRY, ADC_WET, World

    world = World(seed=23)
    world.noise = 0
    world.auto_daynight = False
    device = Device(world)
    for i in range(device.n):
        device.set_low_high(i, ADC_WET, ADC_DRY)
    now = time.time()
    name = "Стенд " + uuid.uuid4().hex[:12]
    device.apply_dp("name_1", name, 0, now)
    device.apply_dp("mode_1", "auto", 0, now)
    device.read_all()
    return device, valid_snapshot


def snapshot(device, validate):
    full_report, *_ = device.report(full=True)
    state = validate(full_report)
    require(len(state) == 38, "Отчёт эмулятора должен содержать 38 полей прямого шлюза")
    return state


async def wait_status(http, token, state):
    deadline = time.monotonic() + STATE_TIMEOUT
    error = ("После закрытия WSS owner не перешёл офлайн" if state is None
             else "Шлюз не подтвердил снимок эмулятора")
    while True:
        current = await asyncio.to_thread(http.request, "Состояние owner", STATUS_PATH, token=token)
        if current.get("online") is (state is not None) and current.get("state", ...) == state:
            return
        require(time.monotonic() < deadline, error)
        await asyncio.sleep(0.25)


def action(http, token, device):
    response = http.request("Действие Умного дома", DEVICES_PATH + "/action", token=token, payload={
        "payload": {"devices": [{"id": device, "capabilities": [
            {"type": ON_OFF, "state": {"instance": "on", "value": False}},
        ]}]},
    })
    target, = response["payload"]["devices"]
    capability, = target["capabilities"]
    require(target["id"] == device and capability["type"] == ON_OFF
            and capability["state"]["instance"] == "on", "Действие вернуло результат для другой возможности")
    return capability["state"]["action_result"]


def failed_action(result):
    code = result.get("error_code")
    if code in ("REMOTE_CONTROL_DISABLED", "DEVICE_UNREACHABLE", "INVALID_ACTION"):
        return f"Команда не подтверждена ({code})"
    return "Команда не подтверждена"


async def receive_command(ws):
    # API Gateway может вернуть пустое тело ответа функции отдельным сообщением WSS.
    frame = await ws.recv()
    while frame in ("", b""):
        frame = await ws.recv()
    return json.loads(frame)


async def run_command(http, ws, token, device):
    requested = asyncio.create_task(asyncio.to_thread(action, http, token, BED))
    received = asyncio.create_task(receive_command(ws))
    try:
        done, _ = await asyncio.wait((requested, received), timeout=HTTP_TIMEOUT,
                                     return_when=asyncio.FIRST_COMPLETED)
        if requested in done:
            result = requested.result()
            require(result.get("status") != "DONE", "Шлюз вернул DONE до ACK")
            raise CheckFailed(failed_action(result))
        require(received in done, "Кадр команды WSS не получен")
        command = received.result()
        require(command.get("v") == 1 and command.get("type") == "command"
                and re.fullmatch(r"[a-z0-9]{32}", command.get("id", ""))
                and type(command.get("expires_at")) is int and command["expires_at"] >= int(time.time())
                and command.get("commands") == {"mode_1": "off"}, "Получен неожиданный кадр команды WSS")
        device.apply_dp("mode_1", "off", 0, time.time())
        await asyncio.wait_for(ws.send(json.dumps({"v": 1, "type": "ack", "id": command["id"], "ok": True})),
                               timeout=HTTP_TIMEOUT)
        result = await requested
        require(result.get("status") == "DONE", failed_action(result))
    finally:
        for task in (received, requested):
            if not task.done():
                task.cancel()
        await asyncio.gather(received, requested, return_exceptions=True)


def query_bed(http, token, state):
    response = http.request("Опрос влажности", DEVICES_PATH + "/query", token=token,
                            payload={"devices": [{"id": BED}]})
    bed, = response["payload"]["devices"]
    require(bed["id"] == BED, "Опрос вернул другую грядку")
    humidity = [p["state"]["value"] for p in bed["properties"] if p["state"]["instance"] == "humidity"]
    require(humidity == [state["humidity_1"]], "Влажность из Умного дома отличается от снимка")
    on_off = [c["state"]["value"] for c in bed["capabilities"] if c["type"] == ON_OFF]
    require(len(on_off) == 1 and on_off[0] is (state["mode_1"] != "off"),
            "Режим из Умного дома отличается от снимка")


async def run_stage(host, config, connect, invalid_status, *, read_only=False):
    http = StageHTTP(host)
    token = await asyncio.to_thread(oauth, http, config)
    await asyncio.to_thread(http.request, "Закрытый разговорный маршрут", "/dialog",
                            payload={"session": {"new": True}}, expected=404)
    await asyncio.to_thread(http.request, "Статус с токеном устройства", STATUS_PATH,
                            token=config["ALICE_DEVICE_TOKEN"], expected=401)
    uri = f"wss://{host}/device/v1"
    options = {"open_timeout": HTTP_TIMEOUT, "close_timeout": 3, "max_size": 16384, "proxy": None}
    try:
        async with connect(uri, additional_headers={"Authorization": "Bearer " + token}, **options):
            raise CheckFailed("WSS ошибочно принял токен Умного дома")
    except invalid_status as exc:
        require(exc.response.status_code in (401, 403), "WSS с токеном Умного дома — ожидался HTTP 401 или 403")
    device, validate = emulator()
    before = snapshot(device, validate)
    initial = await asyncio.to_thread(http.request, "Исходный статус owner", STATUS_PATH, token=token)
    require(initial.get("online") is False and initial.get("state", ...) is None,
            "Owner не офлайн. Подключение эмулятора отменено")
    print("OK — OAuth и границы авторизации, owner офлайн")

    async with connect(uri, additional_headers={"Authorization": "Bearer " + config["ALICE_DEVICE_TOKEN"]},
                       **options) as ws:
        await asyncio.wait_for(ws.send(json.dumps({"v": 1, "type": "state", "seq": 1, "state": before})), HTTP_TIMEOUT)
        await wait_status(http, token, before)
        listing = await asyncio.to_thread(http.request, "Список устройств", DEVICES_PATH, token=token)
        devices = {item["id"]: item for item in listing["payload"]["devices"]}
        from direct import DEVICE_IDS

        require(devices.keys() == set(DEVICE_IDS) and devices[BED]["name"] == before["name_1"]
                and all(item.get("status_info", {}).get("reportable") is True for item in devices.values()),
                "Список устройств не соответствует снимку эмулятора")
        await asyncio.to_thread(query_bed, http, token, before)
        reply = await asyncio.to_thread(http.request, "Разговорный навык", "/dialog/" + config["ALICE_DIALOG_TOKEN"],
                                        payload={"request": {"command": "какая влажность грядки 1"}})
        answer = reply["response"]["text"]
        require(before["name_1"] in answer and f'{before["humidity_1"]} %' in answer,
                "Разговорный навык вернул другую грядку или влажность")
        print(f"OK — WSS, статус из 38 полей, discovery ({len(devices)}), влажность и разговорный навык")

        denied = await asyncio.to_thread(action, http, token, "status")
        require(denied == {"status": "ERROR", "error_code": "INVALID_ACTION"},
                "Датчик состояния должен отклонять команды")
        await wait_status(http, token, before)
        if read_only:
            result = await asyncio.to_thread(action, http, token, BED)
            require(result == {"status": "ERROR", "error_code": "REMOTE_CONTROL_DISABLED"},
                    "Для команды грядке ожидался отказ REMOTE_CONTROL_DISABLED")
            await wait_status(http, token, before)
            await asyncio.to_thread(query_bed, http, token, before)
            try:
                await asyncio.wait_for(receive_command(ws), timeout=0.5)
            except asyncio.TimeoutError:
                pass
            else:
                raise CheckFailed("В режиме чтения получен кадр команды WSS")
            print("OK — команды отклонены, кадра WSS нет, режим грядки остался прежним")
        else:
            await run_command(http, ws, token, device)
            after = snapshot(device, validate)
            require(before["mode_1"] == "auto" and after["mode_1"] == "off", "Режим виртуальной грядки не изменился")
            await asyncio.wait_for(ws.send(json.dumps({"v": 1, "type": "state", "seq": 2, "state": after})), HTTP_TIMEOUT)
            await wait_status(http, token, after)
            await asyncio.to_thread(query_bed, http, token, after)
            print("OK — команда датчику отклонена, команда грядке подтверждена ACK, режим изменился")

    await wait_status(http, token, None)
    print("OK — после отключения WSS owner снова офлайн")


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", required=True, help="Домен отдельного API Gateway")
    parser.add_argument("--config", type=Path, required=True, help="Путь к локальному JSON с секретами стенда")
    parser.add_argument("--simulate-device", action="store_true", required=True,
                        help="Подтверждает, что стенд выделен для эмулятора и изолирован от физического контроллера")
    parser.add_argument("--read-only", action="store_true", help="Проверяет стенд с ALICE_DIRECT_CONTROL=0")
    args = parser.parse_args()
    try:
        host = stage_host(args.host)
        config = load_config(args.config, host)
        try:
            from websockets.asyncio.client import connect
            from websockets.exceptions import InvalidStatus
        except ImportError as exc:
            raise CheckFailed("Установите зависимость: python -m pip install 'websockets>=15,<18'") from exc
        class StageConnect(connect):
            def process_redirect(self, exc):
                return exc

        asyncio.run(run_stage(host, config, StageConnect, InvalidStatus, read_only=args.read_only))
    except CheckFailed as exc:
        print(f"FAIL — {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Исключения клиентов могут включать URL разговора, тело запроса или заголовки.
        print(f"FAIL — ошибка диагностики ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
