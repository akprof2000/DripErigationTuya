#pragma once
#include <Arduino.h>
#include <ArduinoJson.h>
#include <atomic>
#include "alice_socket.h"

class Device;

class AliceLink {
 public:
  static AliceLink* open();   // /alice.json on SD takes precedence over LittleFS
  void publish(const Device& device, JsonObjectConst full, JsonObjectConst changes);
  void handle(Device& device, bool valvesReady);   // only the irrigation task touches Device
  bool pauseNetwork();
  void resume() { _paused = false; }

 private:
  static constexpr uint8_t COMMAND_CAPACITY = 8;
  struct Command {
    uint32_t session, expires;
    uint8_t modeMask;
    char id[65], code[12], value[12];
  };
  struct Ack { uint32_t session; char id[65]; bool ok; };
  struct Snapshot { uint32_t at; char json[2800]; };
  String _host, _token, _ca;
  bool _control = false;
  SemaphoreHandle_t _stateLock = nullptr;
  QueueHandle_t _commands = nullptr, _acks = nullptr;
  Snapshot _staging{};
  std::atomic<bool> _paused{false}, _networkActive{false};
  std::atomic<uint32_t> _session{0};
  std::atomic<uint32_t> _published{0};
  std::atomic<bool> _refresh{true};
  uint32_t _nextSession = 0, _lastPublish = 0;
  uint32_t _lastSample = 0;
  uint8_t _lastSoilMask = 0;
  bool configure(JsonObjectConst config);
  void run();
  bool exchange(AliceSocket& socket);
  bool command(AliceSocket& socket, char* payload, size_t len, uint8_t& pending);
  static bool sendAck(AliceSocket& socket, const char* id, bool ok);
  ~AliceLink();
};
