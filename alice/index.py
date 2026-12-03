"""Навык «Умный дом» для Алисы: контроллер полива через Tuya или прямой WebSocket.

Одна функция Яндекс Облака, вызывается двумя способами:
  * через API Gateway (api-gateway.yaml) — запросы Яндекса и привязка аккаунта (OAuth);
  * по таймеру раз в минуту — состояние отправляется в Яндекс (callback), на нём работают сценарии.

Переменные окружения (секреты задаёт владелец в консоли облака, в код и git не попадают):
  TUYA_ACCESS_ID, TUYA_ACCESS_SECRET, TUYA_DEVICE_ID, TUYA_ENDPOINT (по умолчанию Европа)
  ALICE_PASSWORD     — пароль на странице привязки аккаунта
  ALICE_SECRET       — ключ подписи токенов (любая длинная случайная строка)
  ALICE_CLIENT_ID, ALICE_CLIENT_SECRET — те же, что в настройках авторизации навыка
  YANDEX_SKILL_ID, YANDEX_OAUTH_TOKEN  — для уведомлений об изменении состояния (callback)
  ALICE_TRANSPORT=direct, ALICE_DIRECT_CONTROL=1 — выбор транспорта и разрешение команд
  ALICE_DEVICE_TOKEN, ALICE_DIALOG_TOKEN — отдельные секреты платы и разговорного вебхука
"""
import base64
import hashlib
import hmac
import html
import json
import os
import time
import urllib.parse
import urllib.request

import dialog
import direct
import mapping
import voice_control
from tuya_api import Tuya, TuyaError

USER_ID = "owner"   # навык приватный, пользователь один
CODE_TTL = 600
ACCESS_TTL = 365 * 24 * 3600
REDIRECT_PREFIXES = ("https://social.yandex.net/", "https://social.yandex.ru/")

_tuya = None


def env(name, default=None):
    v = os.environ.get(name, default)
    if v is None:
        raise RuntimeError("не задана переменная окружения " + name)
    return v


def tuya():
    global _tuya
    if _tuya is None:
        _tuya = Tuya(env("TUYA_ACCESS_ID"), env("TUYA_ACCESS_SECRET"),
                     env("TUYA_ENDPOINT", "https://openapi.tuyaeu.com"))
    return _tuya


# ---------------------------------------------------------------------- токены (без хранилища)
def _sig(text):
    return hmac.new(env("ALICE_SECRET").encode(), text.encode(), hashlib.sha256).hexdigest()


def make_token(kind, ttl):
    body = "%s.%d" % (kind, int(time.time()) + ttl)
    return base64.urlsafe_b64encode(body.encode()).decode().rstrip("=") + "." + _sig(body)


def check_token(token, kind):
    try:
        b64, sig = token.rsplit(".", 1)
        body = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)).decode()
        k, until = body.split(".")
        return hmac.compare_digest(sig, _sig(body)) and k == kind and int(until) > time.time()
    except Exception:
        return False


# ---------------------------------------------------------------------- HTTP-ответы
def resp(status, body, ctype="application/json", headers=None):
    h = {"Content-Type": ctype + ("; charset=utf-8" if ctype.startswith("text/") else "")}
    h.update(headers or {})
    if not isinstance(body, str):
        body = json.dumps(body, ensure_ascii=False)
    return {"statusCode": status, "headers": h, "body": body, "isBase64Encoded": False}


def _body(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode()
    return raw


def _header(event, name):
    for k, v in (event.get("headers") or {}).items():
        if k.lower() == name.lower():
            return v
    return ""


# ---------------------------------------------------------------------- OAuth для привязки
LOGIN_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Полив — вход</title>
<style>body{font-family:system-ui,sans-serif;max-width:360px;margin:15vh auto;padding:0 16px}
input,button{width:100%%;font-size:18px;padding:12px;margin-top:12px;box-sizing:border-box}
button{background:#1989fa;color:#fff;border:0;border-radius:8px}.e{color:#c00}</style></head>
<body><h2>Контроллер полива</h2><p>Введите пароль, чтобы подключить его к Алисе.</p>%s
<form method="post"><input type="password" name="password" placeholder="Пароль" autofocus>
%s<button>Подключить</button></form></body></html>"""


def oauth_authorize(event):
    q = dict(event.get("queryStringParameters") or {})
    if event.get("httpMethod") == "POST":
        q.update({k: v[0] for k, v in urllib.parse.parse_qs(_body(event)).items()})
    redirect = q.get("redirect_uri", "")
    if not redirect.startswith(REDIRECT_PREFIXES) or q.get("client_id") != env("ALICE_CLIENT_ID"):
        return resp(400, "неверный запрос привязки", "text/plain")
    hidden = "".join('<input type="hidden" name="%s" value="%s">' % (k, html.escape(q.get(k, "")))
                     for k in ("redirect_uri", "client_id", "state", "response_type", "scope"))
    if event.get("httpMethod") != "POST":
        return resp(200, LOGIN_PAGE % ("", hidden), "text/html")
    if not hmac.compare_digest(q.get("password", ""), env("ALICE_PASSWORD")):
        return resp(200, LOGIN_PAGE % ('<p class="e">Неверный пароль</p>', hidden), "text/html")
    params = {"code": make_token("code", CODE_TTL), "state": q.get("state", ""),
              "client_id": q.get("client_id", "")}
    sep = "&" if "?" in redirect else "?"
    return resp(302, "", "text/plain", {"Location": redirect + sep + urllib.parse.urlencode(params)})


def oauth_token(event):
    form = {k: v[0] for k, v in urllib.parse.parse_qs(_body(event)).items()}
    auth = _header(event, "Authorization")
    if auth.lower().startswith("basic "):
        cid, _, csec = base64.b64decode(auth[6:]).decode().partition(":")
        form.setdefault("client_id", cid)
        form.setdefault("client_secret", csec)
    if form.get("client_id") != env("ALICE_CLIENT_ID") or \
            not hmac.compare_digest(form.get("client_secret", ""), env("ALICE_CLIENT_SECRET")):
        return resp(401, {"error": "invalid_client"})
    grant = form.get("grant_type")
    ok = (grant == "authorization_code" and check_token(form.get("code", ""), "code")) or \
         (grant == "refresh_token" and check_token(form.get("refresh_token", ""), "refresh"))
    if not ok:
        return resp(400, {"error": "invalid_grant"})
    return resp(200, {"access_token": make_token("access", ACCESS_TTL), "token_type": "bearer",
                      "expires_in": ACCESS_TTL, "refresh_token": make_token("refresh", 10 * ACCESS_TTL)})


# ---------------------------------------------------------------------- протокол «Умного дома»
def access_authorized(event):
    auth = _header(event, "Authorization")
    return auth.startswith("Bearer ") and check_token(auth[7:], "access")


def dialog_authorized(path):
    if path == "/dialog":
        return not direct.enabled()
    secret = os.environ.get("ALICE_DIALOG_TOKEN", "")
    return bool(secret and path.startswith("/dialog/")
                and hmac.compare_digest(path[len("/dialog/"):].encode(), secret.encode()))


def _dialog_status():
    if direct.enabled():
        state = direct.snapshot()["state"]
        if state is None:
            raise dialog.Offline()
        return state
    dev_id = env("TUYA_DEVICE_ID")
    if not tuya().online(dev_id):
        raise dialog.Offline()
    return mapping.tuya_readings(tuya().status(dev_id), time.time())


def smart_home(event, path):
    if not access_authorized(event):
        return resp(401, {"error": "unauthorized"})
    rid = _header(event, "X-Request-Id")
    if path.endswith("/user/unlink"):
        return resp(200, {"request_id": rid})
    if direct.enabled():
        deadline = time.monotonic() + direct.ACTION_BUDGET
        if path == "/v1.0/user/devices":
            try:
                devices = direct.devices()
            except Exception:
                return resp(503, {"request_id": rid, "error": "device catalog unavailable"})
            return resp(200, {"request_id": rid, "payload": {"user_id": USER_ID, "devices": devices}})
        try:
            req = json.loads(_body(event) or "{}")
            if path == "/v1.0/user/devices/query":
                devices = direct.query(req["devices"])
            elif path == "/v1.0/user/devices/action":
                devices = direct.action(rid, req["payload"]["devices"], deadline)
            else:
                return resp(404, {"error": "not found"})
        except (KeyError, IndexError, ValueError, TypeError, AttributeError):
            return resp(400, {"error": "invalid request"})
        return resp(200, {"request_id": rid, "payload": {"devices": devices}})
    dev_id = env("TUYA_DEVICE_ID")
    if path.endswith("/user/devices"):
        status = tuya().status(dev_id)
        return resp(200, {"request_id": rid, "payload": {"user_id": USER_ID, "devices": mapping.devices(status)}})
    if path.endswith("/user/devices/query"):
        req = json.loads(_body(event) or "{}")
        try:
            # облако отдаёт последние значения и у выключенного контроллера — смотрим online
            online = tuya().online(dev_id)
            status = mapping.tuya_readings(tuya().status(dev_id), time.time()) if online else {}
        except TuyaError:
            status, online = {}, False
        out = []
        for d in req.get("devices", []):
            if not online:
                out.append({"id": d["id"], "error_code": "DEVICE_UNREACHABLE"})
                continue
            out.append(dict(id=d["id"], **mapping.state(d["id"], status)))
        return resp(200, {"request_id": rid, "payload": {"devices": out}})
    if path.endswith("/user/devices/action"):
        try:
            req = json.loads(_body(event) or "{}")
            out, actions = mapping.prepare_actions(req["payload"]["devices"])
        except (KeyError, ValueError, TypeError, AttributeError):
            return resp(400, {"error": "invalid request"})
        if not actions:
            return resp(200, {"request_id": rid, "payload": {"devices": out}})
        try:
            online = tuya().online(dev_id)
        except TuyaError:
            online = False
        for _, cmds, target in actions:
            if not online:
                result = {"status": "ERROR", "error_code": "DEVICE_UNREACHABLE",
                          "error_message": "контроллер полива не в сети"}
            else:
                try:
                    if cmds:
                        tuya().send(dev_id, cmds)
                    result = {"status": "DONE"}
                except TuyaError as e:
                    result = {"status": "ERROR", "error_code": "DEVICE_UNREACHABLE", "error_message": str(e)}
            target["action_result"] = result
        return resp(200, {"request_id": rid, "payload": {"devices": out}})
    return resp(404, {"error": "not found"})


# ---------------------------------------------------------------------- уведомление Яндекса по таймеру
_last_push = None   # состояние из прошлого push (живёт, пока тёплый контейнер функции)


def push_state(timer_event=None):
    global _last_push
    if direct.enabled():
        skill_id = os.getenv("YANDEX_SKILL_ID")
        if not skill_id or not os.getenv("YANDEX_OAUTH_TOKEN"):
            return "disabled"
        try:
            discovery_sent = direct.push_discovery(post_discovery, skill_id, timer_event or {})
        finally:
            result = direct.push(post_callback)
        return "sent" if discovery_sent else result
    dev_id = env("TUYA_DEVICE_ID")
    status = mapping.tuya_readings(tuya().status(dev_id), time.time())
    online = tuya().online(dev_id)
    devs = []
    for d in mapping.devices(status):
        values = mapping.state(d["id"], status)
        if not online or values.get("error_code") == "DEVICE_UNREACHABLE":
            devs.append({"id": d["id"], "status": "offline"})
            continue
        if d["id"] in ("status", "rain_sensor") and not values.get("properties"):
            continue
        devs.append(dict(id=d["id"], status="online", **values))
    if devs == _last_push:
        return "unchanged"   # Яндекс просит callback только при изменении состояния
    result = post_callback(devs, time.time())
    _last_push = devs
    return result


def post_callback(devs, ts):
    return _post_callback("state", ts, {"user_id": USER_ID, "devices": devs})


def post_discovery(ts):
    return _post_callback("discovery", ts, {"user_id": USER_ID})


def _post_callback(kind, ts, payload):
    body = json.dumps({"ts": ts, "payload": payload}).encode()
    url = "https://dialogs.yandex.net/api/v1/skills/%s/callback/%s" % (env("YANDEX_SKILL_ID"), kind)
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": "OAuth " + env("YANDEX_OAUTH_TOKEN"), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        if r.status != 202 or json.load(r).get("status") != "ok":
            raise RuntimeError("Яндекс не подтвердил callback")
        return r.status


# ---------------------------------------------------------------------- вход
def handler(event, context):
    if "messages" in event:   # таймер
        timer_event = {}
        for message in event["messages"] or []:
            meta = message.get("event_metadata", {})
            if meta.get("event_type") == "yandex.cloud.events.serverless.triggers.TimerMessage":
                timer_event = {k: v for k, v in (
                    ("event_id", meta.get("event_id")), ("trigger_id", message.get("details", {}).get("trigger_id")),
                    ("version_id", getattr(context, "function_version", None))) if v}
                break
        return {"pushed": push_state(timer_event)}
    path = event.get("path") or event.get("url") or "/"
    path = path.split("?")[0].rstrip("/")
    method = event.get("httpMethod", "GET")
    ctx = event.get("requestContext") or {}
    if path == "/device/v1" and ctx.get("eventType"):
        code, changed = direct.ws_event(ctx, _header(event, "Authorization"), _body(event))
        if changed and direct.enabled() and os.getenv("YANDEX_SKILL_ID") and os.getenv("YANDEX_OAUTH_TOKEN"):
            try:
                direct.push(post_callback)
            except Exception as exc:
                # Уже принятый снимок сохранён, таймер повторит доставку.
                print("direct callback:", type(exc).__name__)
        return resp(code, "")
    if path == "/device/v1/status" and method == "GET":
        if not access_authorized(event):
            return resp(401, {"error": "unauthorized"})
        return resp(200, direct.snapshot())

    if path == "/dialog" or path.startswith("/dialog/"):
        if method != "POST" or not dialog_authorized(path):
            return resp(404, {"error": "not found"})
        req = json.loads(_body(event) or "{}")
        bearer = _header(event, "Authorization")
        user = (req.get("session") or {}).get("user") or {}
        access = user.get("access_token")
        authorized = (isinstance(access, str) and bearer.startswith("Bearer ")
                      and hmac.compare_digest(bearer[7:].encode(), access.encode()) and check_token(access, "access"))
        speech = voice_control.handle(req, direct.dialog_control_enabled(), authorized)
        if speech is not None:
            return resp(200, speech)
        return resp(200, dialog.handle(req, _dialog_status))
    if path.endswith("/oauth/authorize"):
        return oauth_authorize(event)
    if path.endswith("/oauth/token"):
        return oauth_token(event)
    if path.endswith("/v1.0") and method == "HEAD":
        return resp(200, "")
    if "/v1.0/" in path:
        return smart_home(event, path)
    return resp(404, {"error": "not found"})
