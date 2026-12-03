"""Устойчивое состояние контроллера и отправка команд в API Gateway."""
import base64
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from functools import lru_cache


_DB_TIMEOUT = 1.25
_WS_API = "https://apigateway-connections.api.cloud.yandex.net/apigateways/websocket/v1/connections/"
_SELECT = """
DECLARE $device_id AS Utf8;
SELECT payload FROM drip_alice_direct_state WHERE device_id = $device_id;
"""
_UPSERT = """
DECLARE $device_id AS Utf8;
DECLARE $payload AS Utf8;
UPSERT INTO drip_alice_direct_state (device_id, payload) VALUES ($device_id, $payload);
"""
_DELETE = """
DECLARE $device_id AS Utf8;
DELETE FROM drip_alice_direct_state WHERE device_id = $device_id;
"""


class DeliveryError(RuntimeError):
    """API Gateway не подтвердил отправку кадра."""


class StoreWriteError(RuntimeError):
    """YDB не подтвердила запись документа."""


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("истекло время облачной операции контроллера")
    return seconds


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class YdbStore:
    def __init__(self, driver, sdk):
        self._driver = driver
        self._sdk = sdk
        self._pool = sdk.QuerySessionPool(driver, size=8)

    def _run(self, operation, timeout, *, readonly):
        deadline = time.monotonic() + timeout
        self._driver.wait(timeout=_remaining(deadline), fail_fast=True)

        def request_settings():
            return self._sdk.BaseRequestSettings().with_timeout(_remaining(deadline))

        def attempt():
            with self._pool.checkout(timeout=_remaining(deadline)) as session:
                return operation(session, request_settings)

        retry = self._sdk.RetrySettings(max_retries=2, idempotent=readonly, backoff_slot_duration=0.01)
        return self._sdk.retry_operation_sync(attempt, retry)

    @staticmethod
    def _select(tx, key, settings, *, commit):
        payload = None
        with tx.execute(_SELECT, parameters={"$device_id": key}, commit_tx=commit, settings=settings) as results:
            for result in results:
                for row in result.rows:
                    payload = row["payload"]
        return payload

    def read(self, key, timeout=_DB_TIMEOUT):
        """Прочитать актуальный снимок документа или вернуть None до первой записи."""
        def read_state(session, settings):
            with session.transaction(self._sdk.QueryOnlineReadOnly()) as tx:
                payload = self._select(tx, key, settings(), commit=True)
            return None if payload is None else json.loads(payload)

        return self._run(read_state, timeout, readonly=True)

    def update(self, key, transition, timeout=_DB_TIMEOUT):
        """Сериализуемо применить callback `state -> (next_state, result)`.

        При конфликте YDB заново читает документ и вызывает callback. Callback
        может менять полученный словарь, но не должен иметь внешних эффектов.
        None вместо нового документа удаляет строку.
        """
        def write_state(session, settings):
            with session.transaction(self._sdk.QuerySerializableReadWrite()) as tx:
                before = self._select(tx, key, settings(), commit=False)
                updated, result = transition(None if before is None else json.loads(before))
                after = None if updated is None else _json(updated)
                if after == before:
                    tx.commit(settings=settings())
                    return result

                params = {"$device_id": key}
                query = _DELETE
                if after is not None:
                    params["$payload"] = after
                    query = _UPSERT
                request_settings = settings()
                try:
                    with tx.execute(query, parameters=params, commit_tx=True, settings=request_settings) as responses:
                        # Статус фиксации приходит при чтении потока ExecuteQuery.
                        for _ in responses:
                            pass
                except self._sdk.Aborted:
                    raise
                except self._sdk.Error as error:
                    # После отправки записи повторяем только подтверждённый откат.
                    raise StoreWriteError("YDB не подтвердила запись состояния") from error
                return result

        return self._run(write_state, timeout, readonly=False)


@lru_cache(maxsize=1)
def _credentials():
    from ydb.iam import MetadataUrlCredentials

    return MetadataUrlCredentials()


_store = None
_store_lock = threading.Lock()


def get_store():
    global _store
    with _store_lock:
        if _store is None:
            # Tuya-режим и тесты навыка не подключаются к YDB.
            import ydb

            driver = ydb.Driver(endpoint=os.environ["YDB_ENDPOINT"], database=os.environ["YDB_DATABASE"],
                                credentials=_credentials())
            _store = YdbStore(driver, ydb)
        return _store


def send(connection_id, payload, timeout=1.0):
    """Отправить текстовый JSON-кадр. False означает, что соединение закрыто."""
    deadline = time.monotonic() + timeout
    data = base64.b64encode(_json(payload).encode("utf-8")).decode("ascii")
    try:
        token = _credentials().token
        address = _WS_API + urllib.parse.quote(connection_id, safe="") + ":send"
        request = urllib.request.Request(address, data=_json({"type": "TEXT", "data": data}).encode("ascii"),
                                         headers={"Authorization": "Bearer " + token,
                                                  "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=_remaining(deadline)):
            return True
    except urllib.error.HTTPError as error:
        error.close()
        if error.code in (404, 410):
            return False
        raise DeliveryError("API Gateway HTTP %d" % error.code) from error
    except OSError as error:
        raise DeliveryError("API Gateway недоступен") from error
