// tls.h 🔐 Проверка TLS-сертификатов серверов Tuya (корневые CA в tls.cpp).
#pragma once

#include <WiFiClientSecure.h>

// Часы идут (время из DS3231 или NTP) — можно проверять сроки действия сертификатов.
bool tlsTimeValid();

// mbedTLS and Arduino's TLS context both require byte-addressable internal RAM.
bool tlsHeapAvailable(size_t freeBytes, size_t largestBlock);

// Настроить клиент на проверку сертификата по корневым CA Tuya.
// Часы ещё не идут (первый старт без RTC, до первого NTP) — соединяемся без проверки
// с предупреждением в лог: иначе плата без батарейки RTC не подключилась бы никогда.
// После NTP все следующие подключения уже проверяют сертификат.
void tlsConfigure(WiFiClientSecure& client);
