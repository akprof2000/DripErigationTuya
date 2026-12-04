"""Контракт устного управления через обычный webhook, реальные receipts и имитацию ACK платы."""
import json
import os
import threading
import time
import unittest
from unittest.mock import patch

import direct
import index
import voice_control
from test_direct import MemoryStore, snapshot


class VoiceControlStore(MemoryStore):
    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()

    def update(self, key, transition, timeout=None):
        # Параллельные ACK не должны перезаписывать квитанции друг друга.
        with self.lock:
            return super().update(key, transition, timeout)


class VoiceControlTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"ALICE_TRANSPORT": "direct", "ALICE_DIALOG_CONTROL": "1",
                                                   "ALICE_DIRECT_CONTROL": "1", "ALICE_DIALOG_TOKEN": "webhook"}))
        self.store = VoiceControlStore()
        self.store.row = {"state": dict(snapshot(), name_1="Огурцы", name_2="Томаты", name_4="Клубника"),
                          "connection": "plate", "seen_at": time.time()}
        self.enterContext(patch.object(direct, "get_store", return_value=self.store))
        self.sent = []
        self.reject = None
        self.enterContext(patch.object(direct, "send", side_effect=self.board))
        self.token = index.make_token("access", 3600)

    def board(self, connection, frame, timeout):
        self.assertEqual(connection, "plate")
        self.assertLessEqual(len(frame["commands"]), 1)
        self.assertGreater(frame["expires_at"], time.time())
        self.sent.append(frame["commands"])
        code, _ = direct.ws_event({"eventType": "MESSAGE", "connectionId": connection}, "",
                                  json.dumps({"v": 1, "type": "ack", "id": frame["id"],
                                              "ok": self.reject not in frame["commands"]}))
        self.assertEqual(code, 200)
        return True

    def talk(self, text, *, mid=0, header=None, session=None, request=None, path="/dialog/webhook", **extra):
        req = {"session": {"session_id": "same-session", "message_id": mid, "user": {"access_token": self.token}},
               "request": {"type": "SimpleUtterance", "command": text, "original_utterance": text},
               "version": "1.0", **extra}
        req["request"].update(request or {})
        req["session"].update(session or {})
        ev = {"httpMethod": "POST", "path": path, "body": json.dumps(req),
              "headers": {"Authorization": "Bearer " + self.token if header is None else header}}
        return json.loads(index.handler(ev, None)["body"])

    def test_named_and_global_modes_use_the_board_commands(self):
        cases = [("включи полив на огурцах", {"mode_1": "on"}), ("включи автополив на огурцах", {"mode_1": "auto"}),
                 ("выключи полив везде", {"mode_all": "off"}), ("включи автополив на всех грядках", {"mode_all": "auto"}),
                 ("включи режим парник на грядке номер 3", {"mode_3": "greenhouse"}),
                 ("включи полив в парнике на клубнике", {"mode_4": "greenhouse"}),
                 ("включи автополив в парнике на огурцах", {"mode_1": "greenhouse"})]
        for mid, (phrase, expected) in enumerate(cases):
            response = self.talk(phrase, mid=mid)
            self.assertIn("подтвердил", response["response"]["text"])
            self.assertEqual(self.sent[-1], expected)
        self.assertEqual(len(self.sent), len(cases))

    def test_short_global_autowater_with_and_without_skill_activation(self):
        cases = (
            ("включи автополив", "Включи автополив!", "auto"),
            ("выключи автополив", "Выключи автополив", "off"),
            ("включи автополив", "Алиса, попроси Дачный полив включи автополив", "auto"),
            ("выключи автополив", "Алиса, спроси у навыка «Дачный полив»: выключи автополив", "off"),
        )
        for mid, (command, original, mode) in enumerate(cases):
            with self.subTest(original=original):
                answer = self.talk(command, mid=mid, request={"original_utterance": original})["response"]["text"]
                self.assertIn("подтвердил", answer)
                self.assertIn("все грядки", answer)
        self.assertEqual(self.sent, [{"mode_all": mode} for _, _, mode in cases])

    def test_infinitive_autowater_commands(self):
        cases = (
            ("включить автополив на всех грядках", "Алиса, попроси Дачный полив включить автополив на всех грядках", "auto"),
            ("включить автопалив парник", "Алиса, попроси Дачный полив включить автопалив парник", "greenhouse"),
            ("выключить автополив", "Алиса, попроси Дачный полив выключить автополив", "off"),
            ("включить автополив", "Включить автополив!", "auto"),
            ("выключить автополив", "Выключить автополив", "off"),
        )
        for mid, (command, original, mode) in enumerate(cases):
            with self.subTest(original=original):
                answer = self.talk(command, mid=mid, request={"original_utterance": original})["response"]["text"]
                self.assertIn("подтвердил", answer)
        self.assertEqual(self.sent, [{"mode_all": mode} for _, _, mode in cases])

    def test_greenhouse_autowater_accepts_the_drip_irrigation_skill_alias(self):
        command = "включи автополив парник на все грядки"
        for mid, activation in enumerate(("Алиса, попроси Капельный полив, ",
                                          "Алиса, спроси у Капельного полива: ",
                                          "Алиса, спроси у навыка «Капельный полив»: ")):
            with self.subTest(activation=activation):
                answer = self.talk(command, mid=mid,
                                   request={"original_utterance": activation + command})["response"]["text"]
                self.assertIn("подтвердил режим «автополив парник»", answer)
        result = self.talk(command, mid=3,
                           request={"original_utterance": "Алиса, попроси Капельный полив не " + command})
        self.assertIn("Команда не отправлена", result["response"]["text"])
        self.assertEqual(self.sent, [{"mode_all": "greenhouse"}] * 3)

    def test_unsafe_infinitive_utterances_do_not_send(self):
        cases = (
            ("включить автополив", "Алиса, попроси Дачный полив не включить автополив"),
            ("включить автополив", "Алиса, попроси Дачный полив включить автополив?"),
            ("включить автополив", "Алиса, попроси Дачный полив выключить автополив"),
            ("включить автополив", "Алиса, попроси Дачный полив включить автополив на огурцах"),
            ("включить автополив", "Алиса, попроси Дачный полив включить автополив если сухо"),
            ("не включить автополив", "не включить автополив"),
            ("включить автополив?", "включить автополив?"),
            ("как включить автополив", "как включить автополив"),
            ("выключить автополив на", "выключить автополив на"),
        )
        for mid, (command, original) in enumerate(cases):
            with self.subTest(original=original):
                answer = self.talk(command, mid=mid, request={"original_utterance": original})["response"]["text"]
                self.assertNotIn("подтвердил", answer)
        self.assertFalse(self.sent)

    def test_exceptions_never_receive_commands_and_retries_reuse_acks(self):
        phrase = "включи автополив на всех грядках, кроме огурцов и томатов"
        self.reject = "mode_8"
        answer = self.talk(phrase)["response"]["text"]
        self.assertIn("3, 4, 5, 6, 7", answer)
        self.assertIn("Нет подтверждения для грядок: 8", answer)
        self.assertEqual(self.talk(phrase)["response"]["text"], answer)
        self.assertNotIn("Контроллер подтвердил", self.talk("выключи полив везде")["response"]["text"])
        self.assertCountEqual(self.sent, [{"mode_%d" % ch: "auto"} for ch in range(3, 9)])

    def test_group_capable_board_applies_the_sequence_to_the_selected_beds(self):
        self.store.row["state"]["group_modes"] = True
        modes = ["off"] * 8

        def apply(connection, frame, timeout):
            for dp, value in frame["commands"].items():
                if dp == "mode_group":
                    for index in range(8):
                        if value["mask"] & (1 << index):
                            modes[index] = value["mode"]
                elif dp == "mode_all":
                    modes[:] = [value] * 8
                else:
                    modes[int(dp.removeprefix("mode_")) - 1] = value
            return self.board(connection, frame, timeout)

        with patch.object(direct, "send", side_effect=apply):
            sequence = (
                ("включи автополив на всех грядках", {"mode_all": "auto"}, ["auto"] * 8),
                ("выключи полив", {"mode_all": "off"}, ["off"] * 8),
                ("включи режим парник на огурцах", {"mode_1": "greenhouse"}, ["greenhouse"] + ["off"] * 7),
                ("включи автополив на всех грядках, кроме огурцов", {"mode_group": {"mask": 254, "mode": "auto"}},
                 ["greenhouse"] + ["auto"] * 7),
                ("выключи полив везде", {"mode_all": "off"}, ["off"] * 8),
            )
            for mid, (phrase, commands, expected) in enumerate(sequence):
                with self.subTest(phrase=phrase):
                    answer = self.talk(phrase, mid=mid)["response"]["text"]
                    self.assertIn("подтвердил", answer)
                    self.assertEqual(self.sent[mid:], [commands])
                    self.assertEqual(modes, expected)

            greenhouse_commands = (
                "включи автополив парник на все грядки",
                "включи автополив парник на всех грядках",
                "включи автополив в парнике",
                "включи автополив парник",
                "включи автопалив парник на все грядки",
                "включи автопалив парник",
            )
            for mid, phrase in enumerate(greenhouse_commands, start=len(sequence)):
                with self.subTest(phrase=phrase):
                    modes[:] = ["off"] * 8
                    answer = self.talk(phrase, mid=mid)["response"]["text"]
                    self.assertIn("подтвердил режим «автополив парник»", answer)
                    self.assertEqual(self.sent[mid:], [{"mode_all": "greenhouse"}])
                    self.assertEqual(modes, ["greenhouse"] * 8)

    def test_greenhouse_autowater_with_exclusions_uses_only_selected_beds(self):
        self.store.row["state"]["group_modes"] = True
        cases = ("включи автополив парник на все грядки, кроме огурцов и томатов",
                 "включи автополив в парнике, кроме огурцов и томатов")
        for mid, phrase in enumerate(cases):
            with self.subTest(phrase=phrase):
                answer = self.talk(phrase, mid=mid)["response"]["text"]
                self.assertIn("3, 4, 5, 6, 7, 8", answer)
        self.assertEqual(self.sent, [{"mode_group": {"mask": 252, "mode": "greenhouse"}}] * len(cases))

    def test_parnik_can_still_be_the_name_of_one_bed(self):
        self.store.row["state"]["name_3"] = "Парник"
        answer = self.talk("включи автополив на парнике")["response"]["text"]
        self.assertIn("подтвердил режим «автополив»", answer)
        answer = self.talk("включи автополив парник", mid=1)["response"]["text"]
        self.assertIn("подтвердил режим «автополив парник»", answer)
        self.assertEqual(self.sent, [{"mode_3": "auto"}, {"mode_all": "greenhouse"}])

    def test_controller_only_home_catalog_preserves_dialog_group_commands(self):
        self.store.row["state"]["group_modes"] = True
        phrase = "включи автополив на всех грядках, кроме огурцов"
        with patch.dict(os.environ, ALICE_HOME_CONTROLLER_ONLY="1"):
            for _ in range(2):
                self.assertIn("подтвердил", self.talk(phrase)["response"]["text"])
        self.assertEqual(self.sent, [{"mode_group": {"mask": 254, "mode": "auto"}}])

    def test_group_rejection_is_final_even_after_firmware_changes(self):
        self.store.row["state"]["group_modes"] = True
        self.reject = "mode_group"
        phrase = "включи автополив на всех грядках, кроме огурцов"
        first = self.talk(phrase)["response"]["text"]
        self.assertIn("не подтвердил", first)
        self.store.row["state"].pop("group_modes")
        self.assertEqual(self.talk(phrase)["response"]["text"], first)
        self.assertEqual(self.sent, [{"mode_group": {"mask": 254, "mode": "auto"}}])

    def test_already_auto_beds_need_one_board_ack_and_timeout_does_not_resend(self):
        self.store.row["state"].update(group_modes=True, mode_8="auto")
        phrase = "включи автополив на всех грядках, кроме огурцов"
        with patch.object(direct, "ACTION_BUDGET", 0.1), patch.object(direct, "send", return_value=True) as send:
            first = self.talk(phrase)["response"]["text"]
            self.assertIn("не подтвердил", first)
            self.assertEqual(self.talk(phrase)["response"]["text"], first)
            send.assert_called_once()
            frame = send.call_args.args[1]
            self.assertEqual(frame["commands"], {"mode_group": {"mask": 254, "mode": "auto"}})
        self.assertEqual(direct.ws_event({"eventType": "MESSAGE", "connectionId": "plate"}, "",
                                        json.dumps({"v": 1, "type": "ack", "id": frame["id"], "ok": True}))[0], 200)
        self.assertIn("2, 3, 4, 5, 6, 7, 8", self.talk(phrase)["response"]["text"])
        self.assertFalse(self.sent)

    def test_legacy_group_replay_after_upgrade_uses_original_receipts(self):
        phrase = "включи автополив на всех грядках, кроме огурцов"
        first = self.talk(phrase)["response"]["text"]
        self.store.row["state"]["group_modes"] = True
        self.assertEqual(self.talk(phrase)["response"]["text"], first)
        self.assertCountEqual(self.sent, [{"mode_%d" % ch: "auto"} for ch in range(2, 9)])

    def test_seven_targets_and_instrumental_or_number(self):
        phrase = "включи режим парника на всех грядках кроме грядки 2"
        self.talk(phrase)
        self.assertCountEqual(self.sent, [{"mode_%d" % n: "greenhouse"} for n in (1, 3, 4, 5, 6, 7, 8)])
        self.talk("включи автополив на всех грядках кроме огурцов и клубники", mid=1)
        self.assertEqual(voice_control.plan("включи полив с огурцами", self.store.row["state"]), ("on", [1]))
        self.assertEqual(voice_control.plan("включи полив на грядке с огурцами", self.store.row["state"]), ("on", [1]))

    def test_short_autowater_except_resolves_the_current_names_and_needs_an_exception(self):
        help_text = self.talk("включи автополив кроме")["response"]["text"]
        self.assertIn("назовите грядки", help_text)
        self.assertFalse(self.sent)
        self.store.row["state"].update(name_1="Грядка 1", name_6="Огурцы")
        self.talk("включи автополив кроме огурцов", mid=1)
        self.assertCountEqual(self.sent, [{"mode_%d" % ch: "auto"} for ch in (1, 2, 3, 4, 5, 7, 8)])
        self.assertEqual(voice_control.plan("включи автополив кроме огурцов и клубники", self.store.row["state"]),
                         ("auto", [1, 2, 3, 5, 7, 8]))

    def test_disjoint_beds_share_a_delivery_budget_without_waiting_for_each_previous_ack(self):
        barrier = threading.Barrier(3, timeout=0.6)
        def concurrent_board(connection, frame, timeout):
            if next(iter(frame["commands"])) in {"mode_2", "mode_3", "mode_4"}:
                barrier.wait()
            return self.board(connection, frame, timeout)
        with patch.object(direct, "send", side_effect=concurrent_board):
            result = self.talk("включи автополив на всех грядках кроме огурцов")
        self.assertIn("2, 3, 4, 5, 6, 7, 8", result["response"]["text"])

    def test_invalid_or_incomplete_command_never_sends(self):
        self.store.row["state"]["name_5"] = "Клубника"
        self.store.row["state"]["name_6"] = "Огурцах через час"
        for mid, phrase in enumerate((
            "включи автополив на всех грядках кроме", "включи автополив на всех грядках кроме неизвестной",
            "включи автополив на всех грядках кроме томатов и", "включи автополив на клубнике",
            "включи автополив парник на неизвестной грядке", "включи автополив в парнике на неизвестной грядке",
            "включи автополив парник на все грядки кроме неизвестной",
            "выключи полив везде на пять минут", "включи автополив на огурцах через час",
            "включи автополив на", "выключи автополив если дождь", "выключи автополив на",
            "не включи полив везде", "не включай полив на огурцах", "включи полив везде?",
            "скажи, включи полив на огурцах", "идёт ли полив на огурцах", "что показывает датчик дождя")):
            self.talk(phrase, mid=mid)
        self.assertFalse(self.sent)

    def test_write_requires_owner_bearer_and_a_matching_current_utterance(self):
        phrase = "включи автополив"
        for params in ({"header": ""}, {"header": "Bearer чужой"}, {"session": {"user": {"user_id": "owner"}}},
                       {"session": {"user": {"access_token": index.make_token("refresh", 30)}}},
                       {"session": {"message_id": False}}, {"session": {"session_id": ""}},
                       {"request": {"original_utterance": "не включай полив везде"}},
                       {"request": {"original_utterance": "Алиса, попроси Дачный полив включи автополив после дождя"}},
                       {"request": {"original_utterance": "Алиса, попроси Дачный полив выключи автополив"}},
                       {"request": {"command": ""}}, {"request": {"type": "ButtonPressed"}},
                       {"request": {"payload": {"command": phrase}}}, {"account_linking_complete_event": {}},
                       {"path": "/dialog/wrong"}):
            self.talk(phrase, **params)
        for token in ("forged", index.make_token("refresh", 30), index.make_token("access", -30)):
            self.talk(phrase, header="Bearer " + token, session={"user": {"access_token": token}})
        self.talk("да", state={"session": {"command": phrase}})
        self.assertEqual(self.talk(phrase, header="", meta={"interfaces": {"account_linking": {}}}),
                         {"version": "1.0", "start_account_linking": {}})
        self.assertEqual(self.talk(phrase, header="")["response"]["text"],
                         "Для управления откройте навык «Дачный полив» в приложении Яндекс, "
                         "повторите команду и нажмите «Авторизоваться».")
        with patch.dict(os.environ, {"ALICE_DIALOG_CONTROL": "0"}):
            self.assertIn("выключено", self.talk(phrase)["response"]["text"])
        with patch.dict(os.environ, {"ALICE_TRANSPORT": "tuya"}), patch.object(index, "tuya") as tuya:
            self.assertIn("выключено", self.talk(phrase, path="/dialog")["response"]["text"])
            tuya.assert_not_called()
        self.assertFalse(self.sent)

    def test_voice_control_is_independent_of_the_smart_home_action_flag(self):
        with patch.dict(os.environ, {"ALICE_DIRECT_CONTROL": "0"}):
            actions = voice_control._devices("off", [0])
            native = direct.action("smart-home", actions, time.monotonic() + 1)
            self.assertEqual(native[0]["capabilities"][0]["state"]["action_result"]["error_code"],
                             "REMOTE_CONTROL_DISABLED")
            self.assertFalse(self.sent)
            self.assertIn("подтвердил", self.talk("выключи полив везде")["response"]["text"])
            self.assertEqual(self.sent, [{"mode_all": "off"}])

    def test_full_summary_is_read_only_and_requires_fresh_data(self):
        result = self.talk("полный статус устройства капельного полива", header="")
        self.assertIn("все клапаны грядок закрыты", result["response"]["text"])
        self.assertIn("1. Огурцы — 41 %, автополив", result["response"]["text"])
        self.store.row["connection"] = None
        self.assertIn("не в сети", self.talk("дай сводку по поливу")["response"]["text"])
        self.assertFalse(self.sent)

    def test_first_empty_command_reads_every_bed_and_keeps_the_session_open(self):
        self.store.row["state"]["name_1"] = "Грядка 1"
        for original in ("", "Дачный полив", "Алиса, запусти навык Дачный полив"):
            result = self.talk("", header="", session={"new": True}, request={"original_utterance": original})
            self.assertFalse(result["response"]["end_session"])
            for ch in range(1, 9):
                self.assertIn("%d. " % ch, result["response"]["text"])
        self.store.row["state"]["name_3"] = "Огурцы"
        focused = self.talk("статус полива огурцов")["response"]["text"]
        self.assertIn("грядка 3", focused)
        self.assertNotIn("Грядка 1", focused)
        self.store.row["connection"] = None
        self.assertIn("не в сети", self.talk("", session={"new": True})["response"]["text"])
        self.assertFalse(self.sent)

    def test_names_must_still_match_on_reservation_and_stale_data_blocks_control(self):
        old_snapshot = direct.snapshot()
        self.store.row["state"]["name_1"] = "Фасоль"
        with patch.object(direct, "snapshot", return_value=old_snapshot):
            answer = self.talk("включи автополив на огурцах")
            self.assertIn("не подтвердил", answer["response"]["text"])
        self.store.row["seen_at"] -= 200
        self.assertIn("не в сети", self.talk("включи полив везде")["response"]["text"])
        self.assertFalse(self.sent)
