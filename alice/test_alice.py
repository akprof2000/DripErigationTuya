"""Тесты навыка без сети: python -m unittest test_alice (из папки alice)."""
import base64
import io
import json
import os
import unittest
import urllib.parse
from unittest.mock import patch

os.environ.update({
    "TUYA_ACCESS_ID": "id", "TUYA_ACCESS_SECRET": "secret", "TUYA_DEVICE_ID": "dev1",
    "ALICE_PASSWORD": "pw", "ALICE_SECRET": "k" * 32, "ALICE_CLIENT_ID": "yandex",
    "ALICE_CLIENT_SECRET": "cs", "YANDEX_SKILL_ID": "skill", "YANDEX_OAUTH_TOKEN": "tok",
})

import dialog     # noqa: E402
import index      # noqa: E402
import mapping    # noqa: E402
from tuya_api import Tuya   # noqa: E402

STATUS = {"mode_%d" % i: "auto" for i in range(1, 9)}
STATUS.update({"humidity_%d" % i: 40 + i for i in range(1, 9)})
STATUS.update({"name_3": "Кабачки", "mode_8": "off", "humidity_8": 5, "rain": True, "drain": False,
               "fault": 0b1000})


class FakeTuya:
    def __init__(self, online=True):
        self.sent = []
        self.is_online = online

    def online(self, dev):
        return self.is_online

    def status(self, dev):
        return dict(STATUS)

    def send(self, dev, cmds):
        self.sent.append(cmds)


class DiscoveryCallbackTest(unittest.TestCase):
    def test_request_and_provider_acknowledgement(self):
        for status, body, accepted in ((202, b'{"status":"ok"}', True),
                                       (202, b'{"status":"error"}', False),
                                       (200, b'{"status":"ok"}', False)):
            response = io.BytesIO(body)
            response.status = status
            with self.subTest(status=status, body=body), patch.object(index.urllib.request, "urlopen",
                                                                     return_value=response) as opener:
                if accepted:
                    self.assertEqual(index.post_discovery(23.5), 202)
                else:
                    with self.assertRaises(RuntimeError):
                        index.post_discovery(23.5)
                request = opener.call_args.args[0]
                self.assertEqual(request.method, "POST")
                self.assertEqual(request.full_url, "https://dialogs.yandex.net/api/v1/skills/skill/callback/discovery")
                self.assertEqual(request.get_header("Authorization"), "OAuth tok")
                self.assertEqual(request.get_header("Content-type"), "application/json")
                self.assertEqual(json.loads(request.data), {"ts": 23.5, "payload": {"user_id": "owner"}})


def call(path, method="POST", body=None, token=True, query=None):
    ev = {"path": path, "httpMethod": method, "headers": {"X-Request-Id": "r1"},
          "body": json.dumps(body) if isinstance(body, dict) else (body or ""),
          "queryStringParameters": query or {}}
    if token:
        ev["headers"]["Authorization"] = "Bearer " + index.make_token("access", 60)
    r = index.handler(ev, None)
    return r, (json.loads(r["body"]) if r["headers"]["Content-Type"].startswith("application/json") and r["body"] else None)


class MappingTest(unittest.TestCase):
    def test_tuya_cache_respects_board_sample_and_channel_mask(self):
        state = dict(STATUS, humidity_1=0, sys_info='{"soil_mask":1,"sampled_at":1900}')
        current = mapping.tuya_readings(state, 2000)
        self.assertEqual(current["humidity_1"], 0)
        self.assertNotIn("humidity_2", current)
        for bad in (dict(state, fault=1), dict(state, sys_info='{"sampled_at":null,"soil_mask":0}'),
                    dict(state, sys_info='{"sampled_at":1500,"soil_mask":255}')):
            self.assertNotIn("rain", mapping.tuya_readings(bad, 2000))
        self.assertEqual(mapping.tuya_readings(STATUS, 2000), STATUS)

    def test_devices(self):
        devs = mapping.devices(STATUS)
        self.assertEqual([d["id"] for d in devs][:3], ["bed_1", "bed_1_auto", "bed_1_greenhouse"])
        by_id = {d["id"]: d["name"] for d in devs}
        self.assertEqual(by_id["bed_3"], "Кабачки")
        self.assertEqual(by_id["bed_3_greenhouse"], "Кабачки в парнике")
        self.assertEqual(by_id["bed_1_auto"], "Растение 1 автополив")
        self.assertEqual(by_id["all_auto"], "Автополив")
        legacy_ids = ["bed_%d%s" % (ch, suffix) for ch in range(1, 9) for suffix in ("", "_auto", "_greenhouse")]
        legacy_ids.extend(["all", "all_auto", "all_greenhouse", "drain", "status"])
        self.assertEqual([d["id"] for d in devs], legacy_ids + ["rain_sensor"])
        self.assertTrue(all(len(d["name"]) <= mapping.NAME_MAX for d in devs))
        self.assertEqual(by_id["all_greenhouse"], "Полив в парнике")

    def test_rain_card_is_a_read_only_contact(self):
        card = next(d for d in mapping.devices(STATUS) if d["id"] == "rain_sensor")
        self.assertEqual((card["type"], card["name"]), ("devices.types.sensor", "Датчик дождя полива"))
        self.assertFalse(card.get("capabilities"))
        self.assertEqual(card["properties"], [{"type": mapping.EVENT, "retrievable": True, "reportable": True,
                                               "parameters": {"instance": "open", "events": [
                                                   {"value": "opened"}, {"value": "closed"}]}}])
        for rain, expected in ((True, "opened"), (False, "closed")):
            self.assertEqual(mapping.state("rain_sensor", {"rain": rain})["properties"][0]["state"],
                             {"instance": "open", "value": expected})
        for status in ({}, {"rain": "false"}):
            self.assertEqual(mapping.state("rain_sensor", status), {"error_code": "DEVICE_UNREACHABLE"})

    def test_mode_switches(self):
        st = lambda d: mapping.state(d, STATUS)["capabilities"][0]["state"]["value"]
        self.assertTrue(st("bed_1_auto"))
        self.assertFalse(st("bed_1_greenhouse"))
        self.assertFalse(st("all_auto"))   # грядка 8 выключена
        on = {"type": mapping.ON_OFF, "state": {"instance": "on", "value": True}}
        off = {"type": mapping.ON_OFF, "state": {"instance": "on", "value": False}}
        self.assertEqual(mapping.commands("bed_4_greenhouse", on), {"mode_4": "greenhouse"})
        self.assertEqual(mapping.commands("bed_4_auto", off), {"mode_4": "off"})
        self.assertEqual(mapping.commands("all_auto", on), {"mode_all": "auto"})

    def test_state(self):
        s = mapping.state("bed_8", STATUS)
        self.assertEqual(s["capabilities"][0]["state"]["value"], False)
        card = next(d for d in mapping.devices(STATUS) if d["id"] == "status")
        self.assertEqual([p["parameters"]["instance"] for p in card["properties"]], ["open"])
        for rain in (False, True):
            state = dict(STATUS, rain=rain, **{"valve_%d" % ch: "forced_close" for ch in range(1, 9)})
            self.assertEqual(mapping.state("status", state)["properties"][0]["state"]["value"], "closed")
            state["valve_1"] = "hyst"
            self.assertEqual(mapping.state("status", state), {"properties": []})
            state["valve_8"] = "open_hum"
            self.assertEqual(mapping.state("status", state)["properties"][0]["state"]["value"], "opened")

    def test_commands(self):
        self.assertEqual(mapping.commands("bed_2", {"type": mapping.ON_OFF, "state": {"instance": "on", "value": True}}),
                         {"mode_2": "on"})
        self.assertEqual(mapping.commands("drain", {"type": mapping.ON_OFF, "state": {"instance": "on", "value": True}}),
                         {"command": "drain"})
        with self.assertRaises(ValueError):
            mapping.commands("status", {"type": mapping.ON_OFF, "state": {"instance": "on", "value": True}})


class DialogTest(unittest.TestCase):
    def ask(self, text):
        return dialog.answer(text, STATUS)

    def test_find_bed(self):
        f = lambda t: dialog.find_bed(t, STATUS)
        self.assertEqual(f("какая влажность грядки 2"), 2)
        self.assertEqual(f("что растёт на пятой грядке"), 5)
        self.assertEqual(f("что растет на первой"), 1)
        self.assertEqual(f("какая влажность кабачков"), 3)
        self.assertIsNone(f("какая влажность сейчас"))

    def test_answers(self):
        self.assertEqual(self.ask("что растёт на грядке 3"), "На грядке 3 — Кабачки.")
        self.assertIn("влажность 43 %", self.ask("какая влажность кабачков"))
        self.assertIn("влажность 47 %", self.ask("какая влажность растения 7"))
        self.assertIn("выключена", self.ask("влажность грядки восемь"))
        all_h = self.ask("какая влажность сейчас")
        self.assertIn("Растение 1 41 %", all_h)
        self.assertIn("Растение 8 5 % (выключена)", all_h)
        self.assertIn("8 — Растение 8", self.ask("что где растёт"))

    def test_watering(self):
        st = dict(STATUS, valve_1="open_hum", valve_3="forced_open", valve_2="close_hum", valve_5="hyst")
        a = lambda q: dialog.answer(q, st)
        for q in ("на каких грядках сейчас идёт полив", "что сейчас поливается"):
            self.assertIn("Сейчас поливаются: Растение 1, Кабачки.", a(q))
            self.assertIn("Положение клапанов неизвестно: Растение 4", a(q))
        self.assertEqual(a("поливаются ли кабачки"), "Кабачки: сейчас идёт полив.")
        self.assertEqual(a("идёт ли полив на грядке 2"), "Растение 2: сейчас полива нет.")
        q = "где идёт полив"
        closed = dict(STATUS, **{"valve_%d" % c: "close_hum" for c in range(1, 9)})
        w = lambda **kw: dialog.answer(q, dict(closed, **kw))
        off = {"mode_%d" % c: "off" for c in range(1, 9)}
        self.assertEqual(w(rain=False), "По данным контроллера все клапаны грядок закрыты.")
        self.assertEqual(w(rain=True), "Полив на паузе: сейчас идёт дождь.")
        self.assertEqual(w(rain=True, night=True), "Полив на паузе: сейчас ночь и идёт дождь.")
        self.assertEqual(w(rain=True, mode_2="greenhouse"),
                         "Полив на паузе: сейчас идёт дождь. Грядки в парнике поливаются как обычно.")
        self.assertEqual(w(rain=True, run_on_rain=True), "По данным контроллера все клапаны грядок закрыты.")
        self.assertEqual(w(rain=False, **off), "Полив не идёт: все грядки выключены.")
        self.assertEqual(w(rain=True, night=True, **off),
                         "Полив не идёт: все грядки выключены. Сейчас к тому же ночь и идёт дождь.")
        self.assertIn("влажность 42 %", a("какая влажность грядки 2"))

    def test_rain_answers_only_for_a_current_sensor_reading(self):
        for q in ("Идёт ли дождь?", "Что показывает датчик дождя полива?",
                  "Алиса, спроси у Дачного полива, идёт ли сейчас дождь",
                  "Капельный полив, идёт ли дождь?",
                  "Алиса, спроси у Капельного полива, идёт ли сейчас дождь"):
            with self.subTest(question=q):
                self.assertEqual(dialog.answer(q, {"rain": True}), "Идёт дождь.")
                self.assertEqual(dialog.answer(q, {"rain": False}), "Дождя нет.")
                self.assertIn("нет показаний", dialog.answer(q, {}))
        for q in ("Идёт ли полив в дождь?", "Поливаются ли кабачки, когда идёт дождь?",
                  "Капельный полив, идёт ли полив в дождь?",
                  "Идёт ли капельный полив, когда идёт дождь?"):
            self.assertIn("клапан", self.ask(q).lower())
            self.assertNotIn("Датчик", self.ask(q))

    def test_full_summary_uses_reported_modes_valves_humidity_and_alarms(self):
        state = dict(STATUS, **{"valve_%d" % ch: "close_hum" for ch in range(1, 9)})
        state.update(valve_2="open_hum", valve_3="forced_open", valve_4="hyst", mode_2="greenhouse",
                     mode_3="on", drain=True, fault=["valves", "filter_clog"])
        for q in ("полный статус устройства капельного полива", "полный статус полива",
                  "полный развёрнутый статус по всем грядкам", "полный статус капельного полива",
                  "полный развернутый статус устройства капельного полива", "статус капельного полива",
                  "что с контроллером полива на даче", "как дела на всех грядках",
                  "Алиса, спроси у Дачного полива, дай сводку по поливу"):
            text = dialog.answer(q, state)
            self.assertIn("открыты клапаны грядок 2 и 3", text)
            self.assertIn("Положение клапанов грядок 4 не определено", text)
            self.assertIn("Идёт дождь. Идёт дренаж.", text)
            self.assertIn("ошибка платы клапанов и засор фильтра", text)
            self.assertIn("2. %s — 42 %%, автополив парник." % mapping.bed_name(state, 2), text)
            self.assertIn("3. Кабачки — 43 %, полив всегда включён.", text)
            for ch in range(1, 9):
                self.assertIn("%d. %s — %d %%" % (ch, mapping.bed_name(state, ch), state["humidity_%d" % ch]), text)
            self.assertNotIn("насос", text)
        text = dialog.answer("полный статус контроллера", {})
        self.assertIn("нет показания влажности", text)
        self.assertNotIn("закрыты", text)
        self.assertNotIn("аварий нет", text)
        self.assertNotIn("сухой", text)

    def test_summary_reports_day_night_permissions_separately_and_fits_a_voice_reply(self):
        state = {"name_%d" % ch: "а" * 25 for ch in range(1, 9)}
        state.update({"mode_%d" % ch: "on" for ch in range(1, 9)})
        state.update(rain=True, drain=False, fault=15, valve_1="open_hum")
        for night in (True, False):
            text = dialog.answer("полный статус полива", dict(state, night=night, run_on_night=not night, run_on_rain=night))
            self.assertIn("Сейчас ночь." if night else "Сейчас день.", text)
            self.assertIn("Автополив ночью запрещён." if night else "Автополив ночью разрешён.", text)
            self.assertIn("Автополив в дождь разрешён." if night else "Автополив в дождь запрещён.", text)
            self.assertIn("Идёт дождь.", text)
            self.assertLessEqual(len(text), 1024)
        text = dialog.answer("полный статус полива", state)
        self.assertIn("Время суток неизвестно.", text)
        self.assertNotIn("Автополив ночью", text)
        self.assertNotIn("Автополив в дождь", text)

    def test_protocol(self):
        index._tuya = FakeTuya()
        for number, (utterance, expected, end_session) in enumerate((
            ("Идёт ли дождь?", "Идёт дождь.", False),
            ("Что растёт на грядке 3?", "На грядке 3 — Кабачки.", False),
            ("Какая пока влажность грядки 3?", "Кабачки, грядка 3: влажность 43 %.", False),
            ("Скажи, спасибо, какая влажность грядки 3?", "Кабачки, грядка 3: влажность 43 %.", False),
            ("Спасибо, до свидания!", "Хорошо, до связи!", True),
        )):
            with self.subTest(utterance=utterance):
                req = {"version": "1.0", "session": {"new": number == 0, "message_id": number},
                       "request": {"command": utterance.lower(), "original_utterance": utterance}}
                r, b = call("/dialog", body=req, token=False)
                self.assertEqual(r["statusCode"], 200)
                self.assertEqual(b["response"], {"text": expected, "end_session": end_session})

    def test_protocol_answers_a_rain_question_addressed_to_the_skill_alias(self):
        index._tuya = FakeTuya()
        req = {"version": "1.0", "session": {"new": True, "message_id": 0},
               "request": {"command": "идёт ли дождь",
                           "original_utterance": "Алиса, спроси у Капельного полива, идёт ли дождь"}}
        r, b = call("/dialog", body=req, token=False)
        self.assertEqual(r["statusCode"], 200)
        self.assertEqual(b["response"], {"text": "Идёт дождь.", "end_session": False})


class ProtocolTest(unittest.TestCase):
    def setUp(self):
        index._tuya = FakeTuya()

    def test_unauthorized(self):
        r, _ = call("/v1.0/user/devices", "GET", token=False)
        self.assertEqual(r["statusCode"], 401)

    def test_ping(self):
        self.assertEqual(call("/v1.0", "HEAD", token=False)[0]["statusCode"], 200)

    def test_devices_and_query(self):
        _, b = call("/v1.0/user/devices", "GET")
        self.assertEqual(b["payload"]["user_id"], "owner")
        _, b = call("/v1.0/user/devices/query", body={"devices": [{"id": "bed_3"}, {"id": "drain"}]})
        self.assertEqual(b["payload"]["devices"][0]["properties"][0]["state"]["value"], 43.0)

    def test_action(self):
        body = {"payload": {"devices": [{"id": "bed_1", "capabilities": [
            {"type": mapping.ON_OFF, "state": {"instance": "on", "value": False}}]}]}}
        _, b = call("/v1.0/user/devices/action", body=body)
        self.assertEqual(b["payload"]["devices"][0]["capabilities"][0]["state"]["action_result"]["status"], "DONE")
        self.assertEqual(index._tuya.sent, [{"mode_1": "off"}])

    def test_tuya_callback_marks_unknown_or_offline_rain_unavailable(self):
        with patch.object(index, "_last_push", None), patch.object(index, "post_callback") as callback:
            for online, reading, present in ((True, False, True), (True, None, False), (False, True, False)):
                index._tuya.is_online = online
                index._last_push = None
                with patch.object(index._tuya, "status", return_value={"rain": reading}):
                    index.push_state()
                devices = callback.call_args.args[0]
                sensor = next(d for d in devices if d["id"] == "rain_sensor")
                self.assertEqual(sensor["status"], "online" if present else "offline")
                self.assertEqual(bool(sensor.get("properties")), present)

    def test_tuya_controller_card_reports_only_valves_in_discovery_query_and_callback(self):
        status = dict(STATUS, **{"valve_%d" % ch: "close_hum" for ch in range(1, 9)})
        with patch.object(index._tuya, "status", return_value=status), patch.object(index, "_last_push", None), \
                patch.object(index, "post_callback") as callback:
            catalog = call("/v1.0/user/devices", "GET")[1]["payload"]["devices"]
            card = next(d for d in catalog if d["id"] == "status")
            self.assertEqual([p["parameters"]["instance"] for p in card["properties"]], ["open"])
            for valve, expected in (("forced_close", "closed"), ("open_hum", "opened"), ("init", None)):
                status["valve_3"] = valve
                card = call("/v1.0/user/devices/query", body={"devices": [{"id": "status"}]})[1]["payload"]["devices"][0]
                properties = [{"type": mapping.EVENT, "state": {"instance": "open", "value": expected}}] if expected else []
                self.assertEqual(card, {"id": "status", "properties": properties})
                index.push_state()
                pushed = [d for d in callback.call_args.args[0] if d["id"] == "status"]
                self.assertEqual(pushed, [dict(card, status="online")] if expected else [])


    def test_offline(self):
        index._tuya = FakeTuya(online=False)
        _, b = call("/v1.0/user/devices/query", body={"devices": [{"id": "bed_1"}]})
        self.assertEqual(b["payload"]["devices"][0]["error_code"], "DEVICE_UNREACHABLE")
        body = {"payload": {"devices": [{"id": "bed_1", "capabilities": [
            {"type": mapping.ON_OFF, "state": {"instance": "on", "value": True}}]}]}}
        _, b = call("/v1.0/user/devices/action", body=body)
        res = b["payload"]["devices"][0]["capabilities"][0]["state"]["action_result"]
        self.assertEqual(res["error_code"], "DEVICE_UNREACHABLE")
        self.assertEqual(index._tuya.sent, [])
        req = {"version": "1.0", "session": {"new": False}, "request": {"original_utterance": "какая влажность сейчас"}}
        _, b = call("/dialog", body=req, token=False)
        self.assertEqual(b["response"]["text"], dialog.OFFLINE)


class OAuthTest(unittest.TestCase):
    Q = {"redirect_uri": "https://social.yandex.net/broker/redirect", "client_id": "yandex",
         "state": "xyz", "response_type": "code"}

    def test_flow(self):
        r, _ = call("/oauth/authorize", "GET", token=False, query=self.Q)
        self.assertEqual(r["statusCode"], 200)
        self.assertIn("password", r["body"])
        form = urllib.parse.urlencode(dict(self.Q, password="bad"))
        r, _ = call("/oauth/authorize", "POST", body=form, token=False)
        self.assertIn("Неверный пароль", r["body"])
        form = urllib.parse.urlencode(dict(self.Q, password="pw"))
        r, _ = call("/oauth/authorize", "POST", body=form, token=False)
        self.assertEqual(r["statusCode"], 302)
        loc = urllib.parse.urlparse(r["headers"]["Location"])
        q = urllib.parse.parse_qs(loc.query)
        self.assertEqual(q["state"], ["xyz"])
        tok_form = urllib.parse.urlencode({"grant_type": "authorization_code", "code": q["code"][0],
                                           "client_id": "yandex", "client_secret": "cs"})
        r, b = call("/oauth/token", "POST", body=tok_form, token=False)
        self.assertEqual(r["statusCode"], 200)
        self.assertTrue(index.check_token(b["access_token"], "access"))

    def test_bad_redirect(self):
        r, _ = call("/oauth/authorize", "GET", token=False, query=dict(self.Q, redirect_uri="https://evil.example/"))
        self.assertEqual(r["statusCode"], 400)

    def test_basic_auth_client(self):
        code = index.make_token("code", 60)
        ev = {"path": "/oauth/token", "httpMethod": "POST",
              "headers": {"Authorization": "Basic " + base64.b64encode(b"yandex:cs").decode()},
              "body": urllib.parse.urlencode({"grant_type": "authorization_code", "code": code})}
        self.assertEqual(index.handler(ev, None)["statusCode"], 200)


class TuyaSignTest(unittest.TestCase):
    def test_sign_example(self):
        # пример из документации Tuya «Sign requests for cloud authorization» (token API)
        t = Tuya("1KAD46OrT9HafiKdsXeg", "4OHBOnWOqaEC1mWXOpVL3yV50s0qGSRC")
        s = t.sign("GET", "/v1.0/token?grant_type=1", b"", "1588925778000", "5138cc3a9033d69856923fd07b491173", False)
        self.assertEqual(len(s), 64)
        self.assertEqual(s, s.upper())

    def test_send_retry(self):
        n = {"cmd": 0}

        def opener(method, url, headers, body):
            if "/token" in url:
                return {"success": True, "result": {"access_token": "AT", "expire_time": 7200}}
            n["cmd"] += 1
            return {"success": n["cmd"] >= 2, "code": 2008, "msg": "too frequent", "result": True}

        import tuya_api
        tuya_api.time.sleep = lambda s: None
        Tuya("id", "secret", opener=opener).send("d", {"mode_4": "on"})
        self.assertEqual(n["cmd"], 2)

    def test_requests(self):
        calls = []

        def opener(method, url, headers, body):
            calls.append((method, url, headers.get("access_token")))
            if "/token" in url:
                return {"success": True, "result": {"access_token": "AT", "expire_time": 7200}}
            if url.endswith("/status"):
                return {"success": True, "result": [{"code": "rain", "value": False}]}
            return {"success": True, "result": True}

        t = Tuya("id", "secret", opener=opener)
        self.assertEqual(t.status("d"), {"rain": False})
        t.send("d", {"mode_1": "on"})
        self.assertEqual(calls[0][2], None)
        self.assertEqual(calls[1][2], "AT")
        self.assertEqual(len([c for c in calls if "/token" in c[1]]), 1)


if __name__ == "__main__":
    unittest.main()
