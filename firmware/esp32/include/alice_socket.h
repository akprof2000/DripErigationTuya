#pragma once
#include <WiFiClientSecure.h>

// The gateway exchanges bounded text messages. Only the network task owns this socket.
class AliceSocket {
 public:
  bool connect(const String& host, const String& authorization, const char* ca);
  bool connected() { return _tls.connected(); }
  bool send(uint8_t opcode, char* data, size_t len);
  // Reuse the same buffer across calls. 1 = complete text, 0 = idle/partial, -1 = connection lost.
  int receive(char* buffer, size_t capacity, size_t& length);
  bool heartbeat();
 private:
  WiFiClientSecure _tls;
  uint32_t _pingAt = 0;
  bool _awaitPong = false;
  uint8_t _fragmentOpcode = 0;
  size_t _partial = 0;
  bool readExact(void* dst, size_t len, uint32_t started);
};
