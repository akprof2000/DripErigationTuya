"""Direct transport through real handler routes with an in-memory transaction boundary."""
import copy
import json
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import direct
import index
import mapping
from test_alice import FakeTuya, STATUS, call


class MemoryStore:
    def __init__(self):
        self.row = None

    def read(self, key, timeout=None):
        return copy.deepcopy(self.row)

    def update(self, key, transition, timeout=None):
        self.row, result = transition(self.read(key))
        return result


def snapshot():
    state = dict(STATUS, night=False, run_on_rain=False, run_on_night=False)
    for i in range(1, 9):
        state.setdefault("name_%d" % i, "Грядка %d" % i)
        state["valve_%d" % i] = "close_hum"
    return state


class DirectTest(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.frames = []
        self.pushes = []
        self.enterContext(patch.dict(os.environ, {"ALICE_TRANSPORT": "direct", "ALICE_DEVICE_TOKEN": "device-secret",
                                                  "ALICE_DIRECT_CONTROL": "0", "ALICE_DIALOG_TOKEN": "dialog-secret",
                                                  "ALICE_HOME_CONTROLLER_ONLY": "0"}))
        self.enterContext(patch.object(direct, "get_store", return_value=self.store))
        self.enterContext(patch.object(index, "post_callback", side_effect=lambda devices, ts: self.pushes.append(devices)))
        self.discovery = self.enterContext(patch.object(index, "post_discovery", return_value=202))
        self.send = self.enterContext(patch.object(direct, "send", side_effect=self.send_ack))
        self.started = int(time.time() * 1000)
        self.seq = 0

    def send_ack(self, connection, frame, timeout):
        self.frames.append(frame)
        self.ws("MESSAGE", connection, body={"v": 1, "type": "ack", "id": frame["id"], "ok": True})
        return True

    def ws(self, event, connection="device-1", body=None, auth="Bearer device-secret", ts=None, message_id=None,
           event_ms=None):
        self.seq += 1
        ctx = {"eventType": event, "connectionId": connection, "connectedAt": self.started if ts is None else ts,
               "requestTimeEpoch": int(time.time() * 1000) if event_ms is None else event_ms,
               "messageId": message_id or "%08d" % self.seq}
        return index.handler({"path": "/device/v1", "requestContext": ctx, "headers": {"Authorization": auth},
                              "body": json.dumps(body)}, None)["statusCode"]

    def report(self, state=None, seq=None, **kwargs):
        frame = {"v": 1, "type": "state", "state": snapshot() if state is None else state}
        if seq is not None:
            frame["seq"] = seq
        return self.ws("MESSAGE", body=frame, **kwargs)

    def ready(self):
        self.assertEqual(self.ws("CONNECT"), 200)
        self.assertEqual(self.report(), 200)

    def action(self, device="drain", value=True):
        req = {"payload": {"devices": [{"id": device, "capabilities": [
            {"type": mapping.ON_OFF, "state": {"instance": "on", "value": value}}]}]}}
        _, body = call("/v1.0/user/devices/action", body=req)
        return body["payload"]["devices"][0]["capabilities"][0]["state"]["action_result"]

    def test_auth_boundaries_and_staging(self):
        self.assertEqual(self.ws("CONNECT", auth="Bearer " + index.make_token("access", 60)), 401)
        self.assertEqual(self.ws("CONNECT", auth=""), 401)
        self.assertEqual(call("/device/v1", body={"requestContext": {"eventType": "CONNECT"}})[0]["statusCode"], 404)
        os.environ["ALICE_TRANSPORT"] = "tuya"
        self.ready()
        self.assertFalse(self.pushes)
        self.assertEqual(call("/device/v1/status", "GET", token=False)[0]["statusCode"], 401)
        self.assertEqual(call("/device/v1/status", "GET")[1]["state"]["humidity_3"], 43)

    def test_partial_and_reordered_snapshots_and_disconnect(self):
        self.ready()
        self.assertEqual(self.report({"rain": True}), 400)
        self.assertEqual(self.report(dict(snapshot(), humidity_1=True)), 400)
        self.assertEqual(self.report(dict(snapshot(), humidity_3=99), message_id="zzz", event_ms=self.started - 1), 200)
        self.assertEqual(call("/device/v1/status", "GET")[1]["state"]["humidity_3"], 43)
        self.assertEqual(self.ws("CONNECT", "device-2", ts=self.started + 1), 200)
        self.assertEqual(self.ws("CONNECT", "device-1"), 409)
        self.assertEqual(self.report(), 403)
        self.ws("DISCONNECT", "device-1")
        self.assertFalse(call("/device/v1/status", "GET")[1]["online"])
        self.assertEqual(self.report(connection="device-2"), 200)
        self.assertTrue(call("/device/v1/status", "GET")[1]["online"])

    def test_gateway_time_and_repeated_message_ids(self):
        self.ws("CONNECT")
        first = self.started - 20

        def bed(value, ident, ms):
            self.assertEqual(self.report(dict(snapshot(), humidity_3=value), message_id=ident, event_ms=ms), 200)
            return call("/device/v1/status", "GET")[1]["state"]["humidity_3"]

        self.assertEqual(bed(39, "9", first), 39)
        self.assertEqual(bed(40, "10", first + 1), 40)
        self.assertEqual(bed(41, 11, first + 1), 41)
        self.assertEqual(bed(42, "12", first + 1), 42)
        self.assertEqual(bed(41, "11", first + 1), 42)
        self.assertEqual(bed(40, "10", first + 1), 42)
        self.assertEqual(bed(39, "9", first + 2), 42)
        self.assertEqual(bed(38, "zz", first), 42)

    def test_sample_clock_is_independent_of_websocket_and_one_bad_bed(self):
        self.ready()
        sampled_at = int(time.time())
        state = dict(snapshot(), humidity_1=0)
        del state["humidity_3"]
        frame = {"type": "state", "v": 1, "sampled_at": sampled_at, "state": state}
        self.assertEqual(self.ws("MESSAGE", body=frame), 200)
        self.assertEqual(direct.query([{"id": "bed_1"}])[0]["properties"][0]["state"]["value"], 0)
        self.assertEqual(direct.query([{"id": "bed_3"}])[0]["error_code"], "DEVICE_UNREACHABLE")
        question = {"request": {"command": "Какая влажность у кабачков?"}}
        reply = call("/dialog/dialog-secret", body=question, token=False)[1]["response"]["text"]
        self.assertIn("Кабачки", reply)
        self.assertIn("нет показания", reply)
        with patch.object(direct.time, "time", return_value=sampled_at + 145):
            self.assertEqual(self.ws("MESSAGE", body=frame), 200)
        with patch.object(direct.time, "time", return_value=sampled_at + 151):
            self.assertTrue(direct.snapshot()["online"])
            self.assertEqual(direct.query([{"id": "rain_sensor"}])[0]["error_code"], "DEVICE_UNREACHABLE")
            self.assertNotIn("humidity_1", direct.snapshot()["state"])
            self.assertEqual(direct.snapshot()["state"]["name_3"], "Кабачки")

    def test_unsampled_or_faulty_board_preserves_names_and_hides_measurements(self):
        self.ready()
        state = snapshot()
        base = {k: v for k, v in state.items() if k not in ("rain", "night")
                and not k.startswith(("valve_", "humidity_"))}
        frame = {"v": 1, "type": "state", "sampled_at": None, "state": base}
        self.assertEqual(self.ws("MESSAGE", body=frame), 200)
        self.assertEqual(direct.query([{"id": "rain_sensor"}])[0]["error_code"], "DEVICE_UNREACHABLE")
        self.assertEqual(direct.query([{"id": "status"}])[0]["error_code"], "DEVICE_UNREACHABLE")
        self.assertEqual(self.ws("MESSAGE", body=dict(frame, state=state)), 400)
        self.assertEqual(self.ws("MESSAGE", body=dict(frame, sampled_at=True)), 400)
        self.assertEqual(self.report(dict(state, fault=4)), 200)
        self.assertNotIn("rain", direct.snapshot()["state"])

    def test_same_gateway_second_uses_device_sequence(self):
        self.ws("CONNECT")
        second = int(time.time())
        earlier_id = "6e4i7prmtd0de1nn2qphm7ss74c35t"
        later_id = "6e4i7pqtip32j10odk0vkv3d4929tr"
        self.report(dict(snapshot(), mode_1="off"), seq=12, message_id=later_id, event_ms=second)
        self.report(dict(snapshot(), mode_1="on"), seq=11, message_id=earlier_id, event_ms=second)
        self.report(dict(snapshot(), mode_1="on"), message_id="legacy", event_ms=second)
        self.assertEqual(self.report(seq=True), 400)
        self.assertEqual(self.report(seq=0), 400)
        self.assertEqual(self.report(seq=2**31), 400)
        state = call("/device/v1/status", "GET")[1]["state"]
        self.assertEqual(state["mode_1"], "off")
        self.assertNotIn("seq", state)
        self.ws("CONNECT", "device-2", ts=self.started + 1)
        self.report(dict(snapshot(), mode_1="on"), seq=1, event_ms=second, connection="device-2")
        self.assertEqual(call("/device/v1/status", "GET")[1]["state"]["mode_1"], "on")

    def test_legacy_same_second_numeric_ids(self):
        self.ws("CONNECT")
        second = int(time.time())
        for ident, mode in [("9", "auto"), ("11", "off"), ("10", "on")]:
            self.report(dict(snapshot(), mode_1=mode), message_id=ident, event_ms=second)
        self.assertEqual(call("/device/v1/status", "GET")[1]["state"]["mode_1"], "off")

    def test_both_skills_and_stale_data(self):
        self.ready()
        _, listing = call("/v1.0/user/devices", "GET")
        self.assertEqual(len(listing["payload"]["devices"]), 30)
        self.assertTrue(listing["payload"]["devices"][0]["status_info"]["reportable"])
        req = {"devices": [{"id": "bed_3"}, {"id": "bed_99"}]}
        _, query = call("/v1.0/user/devices/query", body=req)
        first, unknown = query["payload"]["devices"]
        self.assertEqual(first["properties"][0]["state"]["value"], 43)
        self.assertEqual(unknown["error_code"], "DEVICE_NOT_FOUND")
        question = {"request": {"command": "влажность кабачков"}}
        self.assertEqual(call("/dialog", body=question, token=False)[0]["statusCode"], 404)
        self.assertEqual(call("/dialog/device-secret", body=question, token=False)[0]["statusCode"], 404)
        self.assertIn("43 %", call("/dialog/dialog-secret", body=question, token=False)[1]["response"]["text"])
        with patch.object(direct.time, "time", return_value=time.time() + 151):
            self.assertIn("не в сети", call("/dialog/dialog-secret", body=question, token=False)[1]["response"]["text"])
            self.assertEqual(call("/v1.0/user/devices/query", body=req)[1]["payload"]["devices"][0]["error_code"],
                             "DEVICE_UNREACHABLE")

    def test_ack_and_retry_do_not_repeat_drain(self):
        self.ready()
        self.assertEqual(self.action()["error_code"], "REMOTE_CONTROL_DISABLED")
        os.environ["ALICE_DIRECT_CONTROL"] = "1"
        self.assertEqual(self.action()["status"], "DONE")
        self.assertEqual(self.action()["status"], "DONE")
        self.assertEqual(len(self.frames), 1)
        self.assertEqual(self.frames[0]["commands"], {"command": "drain"})
        self.assertEqual(self.action("bed_1")["error_code"], "INVALID_ACTION")

    def test_conflicting_modes_reject_the_entire_group_on_both_transports(self):
        self.ready()
        cases = (
            [("drain", [True]), ("all_auto", [True]), ("all_greenhouse", [True])],
            [("all", [False]), ("bed_8_auto", [True])],
            [("bed_8_auto", [True]), ("all", [False])],
            [("bed_4", [False]), ("bed_4_greenhouse", [True])],
            [("bed_4_auto", [True, False])],
        )
        for transport in ("direct", "tuya"):
            for group in cases:
                with self.subTest(transport=transport, group=group), patch.dict(os.environ, {
                        "ALICE_DIRECT_CONTROL": "1", "ALICE_TRANSPORT": transport}), patch.object(index, "_tuya", FakeTuya()):
                    devices = [{"id": device, "capabilities": [
                        {"type": mapping.ON_OFF, "state": {"instance": "on", "value": value}} for value in values]}
                        for device, values in group]
                    _, reply = call("/v1.0/user/devices/action", body={"payload": {"devices": devices}})
                    results = [cap["state"]["action_result"] for d in reply["payload"]["devices"]
                               for cap in d["capabilities"]]
                    self.assertEqual(results, [{"status": "ERROR", "error_code": "INVALID_ACTION"}]
                                     * sum(len(values) for _, values in group))
                    self.assertFalse(self.frames)
                    self.assertFalse(self.store.row.get("receipts"))
                    self.assertFalse(index._tuya.sent)

    def test_matching_global_and_individual_modes_remain_compatible(self):
        self.ready()
        for transport in ("direct", "tuya"):
            with self.subTest(transport=transport), patch.dict(os.environ, {
                    "ALICE_DIRECT_CONTROL": "1", "ALICE_TRANSPORT": transport}), patch.object(index, "_tuya", FakeTuya()):
                devices = [{"id": device, "capabilities": [
                    {"type": mapping.ON_OFF, "state": {"instance": "on", "value": False}}]}
                    for device in ("bed_2", "bed_2_auto", "all_greenhouse")]
                _, reply = call("/v1.0/user/devices/action", body={"payload": {"devices": devices}})
                for item in reply["payload"]["devices"]:
                    self.assertEqual(item["capabilities"][0]["state"]["action_result"], {"status": "DONE"})
                commands = [frame["commands"] for frame in self.frames] if transport == "direct" else index._tuya.sent
                self.assertIn({"mode_all": "off"}, commands)

    def test_unknown_send_result_and_late_ack(self):
        self.ready()
        os.environ["ALICE_DIRECT_CONTROL"] = "1"
        self.send.side_effect = TimeoutError()
        with patch.object(direct, "ACTION_BUDGET", 0.15):
            self.assertEqual(self.action()["error_code"], "DEVICE_UNREACHABLE")
            frame = self.send.call_args.args[1]
            self.assertEqual(self.action()["error_code"], "DEVICE_UNREACHABLE")
        self.assertEqual(self.send.call_count, 1)
        self.ws("MESSAGE", body={"v": 1, "type": "ack", "id": frame["id"], "ok": True})
        self.assertEqual(self.action()["status"], "DONE")

    def test_change_callback_and_offline_timer(self):
        self.ready()
        self.assertEqual(len(self.pushes), 1)
        self.assertEqual(self.pushes[0][0]["status"], "online")
        self.report()
        self.assertEqual(len(self.pushes), 1)
        self.report(dict(snapshot(), humidity_3=88))
        self.assertEqual([d["id"] for d in self.pushes[-1]], ["bed_3"])
        with patch.object(direct.time, "time", return_value=time.time() + 151):
            index.push_state()
            index.push_state()
        self.assertEqual(len(self.pushes), 3)
        self.assertEqual(self.pushes[-1][0], {"id": "bed_1", "status": "offline"})

    def test_no_data_when_ydb_unavailable(self):
        with patch.object(self.store, "read", side_effect=TimeoutError()):
            req = {"devices": [{"id": "status"}]}
            result = call("/v1.0/user/devices/query", body=req)[1]["payload"]["devices"][0]
            self.assertEqual(result, {"id": "status", "error_code": "DEVICE_UNREACHABLE"})

    def test_negative_ack_and_device_bearer_cannot_run_action(self):
        self.ready()
        os.environ["ALICE_DIRECT_CONTROL"] = "1"
        def reject(connection, frame, timeout):
            ack = {"v": 1, "type": "ack", "id": frame["id"], "ok": False}
            self.assertEqual(self.ws("MESSAGE", "other", ack), 403)
            self.assertEqual(self.ws("MESSAGE", connection, ack), 200)
            return True
        self.send.side_effect = reject
        self.assertEqual(self.action()["error_code"], "INVALID_ACTION")
        self.assertEqual(self.action()["error_code"], "INVALID_ACTION")
        self.assertEqual(self.send.call_count, 1)
        ev = {"path": "/v1.0/user/devices/action", "headers": {"Authorization": "Bearer device-secret"}}
        self.assertEqual(index.handler(ev, None)["statusCode"], 401)

    def test_control_requires_a_known_writable_id_and_boolean(self):
        self.ready()
        os.environ["ALICE_DIRECT_CONTROL"] = "1"
        self.assertEqual(self.action("bed_99")["error_code"], "INVALID_ACTION")
        self.assertEqual(self.action("status")["error_code"], "INVALID_ACTION")
        self.assertEqual(self.action("rain_sensor")["error_code"], "INVALID_ACTION")
        self.assertEqual(self.action("bed_1", "false")["error_code"], "INVALID_ACTION")
        self.assertEqual(self.action("drain", False)["error_code"], "INVALID_ACTION")
        self.send.assert_not_called()

    def test_closed_connection_is_offline(self):
        self.ready()
        os.environ["ALICE_DIRECT_CONTROL"] = "1"
        self.send.side_effect = lambda *args, **kwargs: False
        self.assertEqual(self.action()["error_code"], "DEVICE_UNREACHABLE")
        self.assertFalse(call("/device/v1/status", "GET")[1]["online"])

    def test_failed_callback_retried_by_timer(self):
        self.ws("CONNECT")
        with patch.object(index, "post_callback", side_effect=TimeoutError()):
            self.assertEqual(self.report(), 200)
        self.assertEqual(index.push_state(), "sent")
        self.assertEqual(index.push_state(), "unchanged")
        self.assertEqual(len(self.pushes), 1)

    def test_old_socket_can_only_ack_its_own_command(self):
        self.ready()
        os.environ["ALICE_DIRECT_CONTROL"] = "1"

        def reconnect(connection, frame, timeout):
            self.ws("CONNECT", "device-2", ts=self.started + 1)
            ack = {"v": 1, "type": "ack", "id": frame["id"], "ok": True}
            self.assertEqual(self.ws("MESSAGE", "device-2", ack), 403)
            self.assertEqual(self.ws("MESSAGE", connection, ack), 200)
            self.assertEqual(self.report(connection=connection), 403)
            return True

        self.send.side_effect = reconnect
        self.assertEqual(self.action()["status"], "DONE")
        self.send.assert_called_once()

    def overlap_callback(self):
        self.ws("CONNECT")
        transitions = []

        def overlap(devices, ts):
            transitions.append(devices[0]["status"])
            if len(transitions) == 1:
                self.ws("DISCONNECT")
                self.ws("CONNECT", "device-2", ts=self.started + 1)
                self.report(connection="device-2")

        self.enterContext(patch.object(index, "post_callback", side_effect=overlap))
        return transitions

    def test_short_disconnect_during_callback_preserves_both_edges(self):
        transitions = self.overlap_callback()
        self.report()
        self.assertEqual(transitions, ["online", "offline", "online"])
        self.assertEqual(index.push_state(), "sent")  # первый discovery после снимка
        self.assertEqual(index.push_state(), "unchanged")

    def timer(self):
        message = {"event_metadata": {"event_type": "yandex.cloud.events.serverless.triggers.TimerMessage",
                                      "event_id": "event-1"}, "details": {"trigger_id": "timer-1"}}
        return index.handler({"messages": [message]}, SimpleNamespace(function_version="version-1"))["pushed"]

    def test_discovery_timer_tracks_names_separately_from_sensor_deltas(self):
        self.ready()
        self.discovery.assert_not_called()
        self.assertEqual(self.timer(), "sent")
        marker = self.store.row["discovery_sent"]
        self.assertEqual(marker["names"]["name_3"], "Кабачки")
        self.assertEqual((marker["trigger_id"], marker["event_id"], marker["version_id"]),
                         ("timer-1", "event-1", "version-1"))
        self.assertGreater(marker["accepted_at"], 0)
        self.report()
        self.report(dict(snapshot(), humidity_1=88))
        self.assertEqual(self.timer(), "unchanged")
        state_push_count = len(self.pushes)
        self.report(dict(snapshot(), humidity_1=88, name_3="Томаты"))
        self.assertEqual(self.timer(), "sent")
        self.assertEqual(self.timer(), "unchanged")
        self.assertEqual(len(self.pushes), state_push_count)
        self.assertEqual(self.discovery.call_count, 2)
        self.assertEqual(self.store.row["discovery_sent"]["names"]["name_3"], "Томаты")
        os.environ["YANDEX_SKILL_ID"] = "second-skill"
        self.assertEqual(self.timer(), "sent")
        self.assertEqual(self.store.row["discovery_sent"]["skill_id"], "second-skill")

    def test_controller_only_home_routes_and_legacy_transport(self):
        os.environ.update(ALICE_HOME_CONTROLLER_ONLY="1", ALICE_DIRECT_CONTROL="1")
        cards = call("/v1.0/user/devices", "GET")[1]["payload"]["devices"]
        old = next(card for card in mapping.devices({}) if card["id"] == "status")
        self.assertEqual(cards, [dict(old, name="Капельный полив", status_info={"reportable": True})])
        self.ready()
        self.report(dict(snapshot(), valve_8="forced_open", rain=False))
        ids = [{"id": device} for device in direct.DEVICE_IDS]
        query = call("/v1.0/user/devices/query", body={"devices": ids})[1]["payload"]["devices"]
        for device, result in zip(ids, query, strict=True):
            if device["id"] == "status":
                self.assertEqual(result["properties"][0]["state"], {"instance": "open", "value": "opened"})
            else:
                self.assertEqual(result, dict(device, error_code="DEVICE_NOT_FOUND"))
        capability = {"type": mapping.ON_OFF, "state": {"instance": "on", "value": True}}
        actions = {"payload": {"devices": [dict(d, capabilities=[capability]) for d in ids]}}
        for _ in range(2):
            results = call("/v1.0/user/devices/action", body=actions)[1]["payload"]["devices"]
            for device, result in zip(ids, results, strict=True):
                code = "INVALID_ACTION" if device["id"] == "status" else "DEVICE_NOT_FOUND"
                self.assertEqual(result, dict(device, action_result={"status": "ERROR", "error_code": code}))
        self.assertFalse(self.frames)
        self.assertFalse(self.store.row.get("receipts"))
        question = {"request": {"command": "Какая влажность у кабачков?"}}
        reply = call("/dialog/dialog-secret", body=question, token=False)[1]["response"]["text"]
        self.assertIn("43", reply)
        with patch.dict(os.environ, ALICE_TRANSPORT="tuya"), patch.object(index, "tuya", return_value=FakeTuya()):
            self.assertEqual(call("/v1.0/user/devices", "GET")[1]["payload"]["devices"], mapping.devices(STATUS))
            self.assertEqual(self.action("bed_8_auto"), {"status": "DONE"})

    def test_switching_home_catalog_retries_discovery_and_state_both_ways(self):
        self.ready()
        self.timer()
        self.discovery.reset_mock()
        for only in (True, False):
            with self.subTest(controller_only=only):
                os.environ["ALICE_HOME_CONTROLLER_ONLY"] = "1" if only else "0"
                self.pushes.clear()
                self.report(dict(snapshot(), valve_8="forced_open" if only else "forced_close"))
                self.discovery.side_effect = TimeoutError()
                with self.assertRaises(TimeoutError):
                    self.timer()
                self.assertFalse(self.pushes)
                self.discovery.side_effect = None
                with patch.object(index, "post_callback", side_effect=TimeoutError()):
                    with self.assertRaises(TimeoutError):
                        self.timer()
                marker = self.store.row["discovery_sent"]
                self.assertEqual(marker["catalog_version"], 4 if only else 3)
                self.assertEqual(self.timer(), "sent")
                self.assertEqual([d["id"] for d in self.pushes[-1]], ["status"] if only else list(direct.DEVICE_IDS))
                self.assertEqual(self.timer(), "unchanged")
                self.assertEqual(self.discovery.call_count, 2)
                self.discovery.reset_mock()
                if only:
                    self.report(dict(snapshot(), valve_8="forced_open", humidity_1=1, name_3="Фасоль"))
                    self.assertEqual(self.timer(), "unchanged")
                    self.assertEqual(len(self.pushes), 1)
                    self.discovery.assert_not_called()

    def test_rollback_after_unconfirmed_discovery_reannounces_the_original_catalog(self):
        self.ready()
        self.timer()
        self.discovery.reset_mock()
        with patch.dict(os.environ, ALICE_HOME_CONTROLLER_ONLY="1"):
            self.discovery.side_effect = TimeoutError()
            with self.assertRaises(TimeoutError):
                self.timer()
        self.discovery.side_effect = None
        self.assertEqual(self.timer(), "sent")
        self.assertEqual(self.discovery.call_count, 2)
        self.assertEqual([d["id"] for d in self.pushes[-1]], list(direct.DEVICE_IDS))
        self.assertEqual(self.timer(), "unchanged")

    def test_controller_only_preserves_availability_until_discovery_is_accepted(self):
        os.environ["ALICE_HOME_CONTROLLER_ONLY"] = "1"
        self.ready()
        self.ws("DISCONNECT")
        self.assertFalse(self.pushes)
        self.timer()
        self.assertEqual(self.pushes, [[{"id": "status", "status": "online"}],
                                      [{"id": "status", "status": "offline"}]])
        self.assertEqual(direct.query([{"id": "status"}]), [{"id": "status", "error_code": "DEVICE_UNREACHABLE"}])

    def test_previous_catalog_gets_one_discovery_then_initial_rain_even_without_a_new_frame(self):
        self.ready()
        row = self.store.row
        row["discovery_sent"] = {"skill_id": "skill", "names": row["discovery_names"],
                                 "revision": row["discovery_revision"], "accepted_at": time.time() - 100}
        self.assertNotIn("rain_sensor", row["pushed"])
        self.discovery.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.timer()
        self.assertNotIn("catalog_version", self.store.row["discovery_sent"])
        self.assertNotIn("rain_sensor", self.store.row["pushed"])
        self.discovery.reset_mock(side_effect=True)
        with patch.object(index, "post_callback", side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError):
                self.timer()
        self.assertEqual(self.store.row["discovery_sent"]["catalog_version"], 3)
        self.assertNotIn("rain_sensor", self.store.row["pushed"])
        self.assertEqual(self.timer(), "sent")
        contact = {"type": mapping.EVENT, "state": {"instance": "open", "value": "opened"}}
        self.assertEqual(self.pushes[-1], [
            {"id": "status", "status": "online", "properties": [
                {"type": mapping.EVENT, "state": {"instance": "open", "value": "closed"}}]},
            {"id": "rain_sensor", "status": "online", "properties": [contact]}])
        self.assertEqual(self.timer(), "unchanged")
        self.discovery.assert_called_once()
        self.report(dict(snapshot(), rain=False))
        self.assertEqual([d["id"] for d in self.pushes[-1]], ["rain_sensor"])
        self.assertEqual(self.pushes[-1][-1]["properties"][0]["state"]["value"], "closed")
        question = {"request": {"command": "идёт ли дождь"}}
        self.assertEqual("Дождя нет.", call("/dialog/dialog-secret", body=question, token=False)[1]["response"]["text"])
        query = {"devices": [{"id": "rain_sensor"}]}
        card = call("/v1.0/user/devices/query", body=query)[1]["payload"]["devices"][0]
        self.assertEqual(card["properties"][0]["state"]["value"], "closed")
        self.ws("DISCONNECT")
        self.assertEqual(self.pushes[-1][-1], {"id": "rain_sensor", "status": "offline"})
        card = call("/v1.0/user/devices/query", body=query)[1]["payload"]["devices"][0]
        self.assertEqual(card, {"id": "rain_sensor", "error_code": "DEVICE_UNREACHABLE"})
        self.assertIn("не в сети", call("/dialog/dialog-secret", body=question, token=False)[1]["response"]["text"])

    def test_discovery_offline_reconnect_and_migration(self):
        self.ready()
        row = self.store.row
        del row["discovery_names"], row["discovery_revision"]
        row["connection"] = None
        devices = call("/v1.0/user/devices", "GET")[1]["payload"]["devices"]
        self.assertEqual({d["id"] for d in devices}, set(direct.DEVICE_IDS))
        self.assertEqual(next(d["name"] for d in devices if d["id"] == "bed_3"), "Кабачки")
        self.assertEqual(self.ws("CONNECT", "device-2", ts=self.started + 1), 200)
        self.assertIsNone(self.store.row["state"])
        self.assertEqual(self.timer(), "sent")
        devices = call("/v1.0/user/devices", "GET")[1]["payload"]["devices"]
        self.assertEqual(next(d["name"] for d in devices if d["id"] == "bed_3_auto"), "Кабачки автополив")
        self.assertEqual(direct.query([{"id": "bed_3"}])[0]["error_code"], "DEVICE_UNREACHABLE")

    def test_legacy_snapshot_missing_rain_initially_reports_sensor_offline(self):
        self.ready()
        del self.store.row["state"]["rain"]
        self.assertEqual(self.timer(), "sent")
        self.assertEqual(self.store.row["pushed"]["rain_sensor"], {"id": "rain_sensor", "status": "offline"})
        self.report(dict(snapshot(), rain=False))
        self.assertEqual(self.store.row["pushed"]["rain_sensor"]["status"], "online")
        self.assertEqual(self.store.row["pushed"]["rain_sensor"]["properties"][0]["state"]["value"], "closed")

    def test_discovery_waits_for_real_names_and_oauth(self):
        self.ws("CONNECT")
        self.assertEqual(self.timer(), "unchanged")
        self.assertEqual(call("/v1.0/user/devices", "GET")[0]["statusCode"], 503)
        with patch.dict(os.environ, {"YANDEX_OAUTH_TOKEN": ""}):
            self.report()
            self.assertEqual(self.timer(), "disabled")
        self.assertFalse(self.pushes)
        self.discovery.assert_not_called()
        self.assertEqual(self.timer(), "sent")
        with patch.object(self.store, "read", side_effect=TimeoutError()):
            self.assertEqual(call("/v1.0/user/devices", "GET")[0]["statusCode"], 503)

    def test_failed_discovery_is_retried_and_state_is_independent(self):
        self.ready()
        self.discovery.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.timer()
        self.assertNotIn("discovery_sent", self.store.row)
        self.assertNotIn("discovery_owner", self.store.row)
        self.discovery.side_effect = None
        self.report(dict(snapshot(), humidity_3=77))
        self.assertEqual([d["id"] for d in self.pushes[-1]], ["bed_3"])
        self.assertEqual(self.timer(), "sent")
        self.assertEqual(self.timer(), "unchanged")

    def test_simultaneous_timer_and_rename_while_discovery_is_in_flight(self):
        self.ready()
        def overlap(ts):
            self.assertEqual(self.timer(), "unchanged")
            self.report(dict(snapshot(), name_3="Томаты"))
            # Яндекс мог прочитать промежуточное имя во время callback.
            self.report(snapshot())
        self.discovery.side_effect = overlap
        self.assertEqual(self.timer(), "sent")
        self.assertEqual(self.discovery.call_count, 1)
        self.assertLess(self.store.row["discovery_sent"]["revision"], self.store.row["discovery_revision"])
        self.discovery.side_effect = None
        self.assertEqual(self.timer(), "sent")
        self.assertEqual(self.timer(), "unchanged")

    def test_expired_discovery_ticket_cannot_overwrite_newer_success(self):
        self.ready()
        now = time.time()

        def takeover(ts):
            self.report(dict(snapshot(), name_3="Фасоль"))
            self.discovery.side_effect = None
            with patch.object(direct.time, "time", return_value=now + 40):
                self.assertEqual(self.timer(), "sent")

        self.discovery.side_effect = takeover
        self.assertEqual(self.timer(), "sent")
        self.assertEqual(self.store.row["discovery_sent"]["names"]["name_3"], "Фасоль")
        self.assertEqual(self.timer(), "unchanged")

    def test_long_card_name_only_notifies_for_visible_changes(self):
        self.ws("CONNECT")
        visible = "а" * mapping.NAME_MAX
        self.report(dict(snapshot(), name_1=visible + "х"))
        self.assertEqual(self.timer(), "sent")
        listing = direct.devices()
        self.assertEqual(listing[0]["name"], visible)
        self.assertTrue(all(len(d["name"]) <= mapping.NAME_MAX for d in listing))
        self.report(dict(snapshot(), name_1=visible + "у"))
        self.assertEqual(self.timer(), "unchanged")

    def test_controls_in_bed_name_do_not_disable_other_readings(self):
        self.ws("CONNECT")
        self.assertEqual(self.report(dict(snapshot(), name_2="\tМоя\x00\n грядка\x7f")), 200)
        state = call("/device/v1/status", "GET")[1]["state"]
        self.assertEqual(state["name_2"], "Моя грядка")
        self.assertEqual(state["humidity_3"], 43)

    def test_timer_resumes_remaining_edges_after_delivery_budget(self):
        transitions = self.overlap_callback()
        with patch.object(direct, "PUSH_BATCH", 1):
            self.report()
            self.assertEqual(transitions, ["online"])
        self.assertEqual(index.push_state(), "sent")
        self.assertEqual(transitions, ["online", "offline", "online"])

    def test_v2_migration_replaces_only_the_controller_card_and_keeps_bed_humidity(self):
        self.ws("CONNECT")
        state = dict(snapshot(), **{"mode_%d" % i: "off" for i in range(1, 9)})
        self.report(state)
        self.timer()
        self.store.row["discovery_sent"]["catalog_version"] = 2
        self.store.row["pushed"]["status"]["properties"] = [
            {"type": mapping.EVENT, "state": {"instance": "open", "value": "opened"}},
            {"type": mapping.EVENT, "state": {"instance": "water_leak", "value": "dry"}},
            {"type": mapping.EVENT, "state": {"instance": "water_level", "value": "normal"}},
            {"type": mapping.FLOAT, "state": {"instance": "humidity", "value": 0}}]
        self.pushes.clear()
        self.discovery.reset_mock()
        self.assertEqual(direct.push(index.post_callback), "unchanged")
        self.assertEqual(self.timer(), "sent")
        self.discovery.assert_called_once()
        self.assertEqual(self.store.row["discovery_sent"]["catalog_version"], 3)
        self.assertEqual(self.pushes, [[{"id": "status", "status": "online", "properties": [
            {"type": mapping.EVENT, "state": {"instance": "open", "value": "closed"}}]}]])
        self.assertEqual(self.timer(), "unchanged")
        cards = direct.query([{"id": "bed_%d" % ch} for ch in range(1, 9)])
        for ch, card in enumerate(cards, 1):
            self.assertEqual(card["properties"][0]["state"], {"instance": "humidity", "value": state["humidity_%d" % ch]})
        self.report(dict(state, valve_5="init"))
        self.assertEqual(self.pushes[-1], [{"id": "status", "status": "online"}])
        self.assertEqual(direct.query([{"id": "status"}]), [{"id": "status", "properties": []}])
        self.report(dict(state, valve_5="forced_open"))
        self.assertEqual(self.pushes[-1][0]["properties"][0]["state"]["value"], "opened")
