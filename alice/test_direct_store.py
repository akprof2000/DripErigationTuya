"""Проверки границ YDB и API Gateway без сетевых вызовов."""
import base64
import json
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import direct_store


class GatewayTest(unittest.TestCase):
    def test_send_text_frame_with_iam_and_base64(self):
        command = {"type": "command", "id": "c1", "code": "name_1", "value": "Кабачки"}
        with patch.object(direct_store, "_credentials", return_value=SimpleNamespace(token="test-token")), \
             patch.object(direct_store.urllib.request, "urlopen") as open_url:
            self.assertTrue(direct_store.send("connection:id", command))

        request = open_url.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/connection%3Aid:send"))
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        frame = json.loads(request.data)
        self.assertEqual(frame["type"], "TEXT")
        self.assertEqual(json.loads(base64.b64decode(frame["data"])), command)

    def test_closed_connection_and_temporary_error_are_distinct(self):
        for code in (404, 410, 503):
            error = urllib.error.HTTPError("https://example.invalid", code, "", {}, None)
            with self.subTest(code=code), \
                 patch.object(direct_store, "_credentials", return_value=SimpleNamespace(token="test-token")), \
                 patch.object(direct_store.urllib.request, "urlopen", side_effect=error):
                if code == 503:
                    with self.assertRaises(direct_store.DeliveryError):
                        direct_store.send("connection", {})
                else:
                    self.assertFalse(direct_store.send("connection", {}))


class StoreTest(unittest.TestCase):
    def test_mutation_commits_in_the_transaction_that_read_the_state(self):
        sdk = MagicMock()
        store = direct_store.YdbStore(MagicMock(), sdk)
        sdk.retry_operation_sync.side_effect = lambda attempt, settings: attempt()
        session = sdk.QuerySessionPool.return_value.checkout.return_value.__enter__.return_value
        transaction = session.transaction.return_value.__enter__.return_value
        query_results = transaction.execute.return_value.__enter__.return_value
        query_results.__iter__.side_effect = lambda: iter([SimpleNamespace(rows=[{"payload": '{"seq":1}'}])])

        self.assertEqual(store.update("owner", lambda old: ({"seq": old["seq"] + 1}, "accepted")), "accepted")
        self.assertEqual(transaction.execute.call_count, 2)
        lookup, write = transaction.execute.call_args_list
        self.assertEqual(lookup.kwargs["parameters"], {"$device_id": "owner"})
        self.assertFalse(lookup.kwargs["commit_tx"])
        self.assertEqual(write.kwargs["parameters"], {"$device_id": "owner", "$payload": '{"seq":2}'})
        self.assertTrue(write.kwargs["commit_tx"])
