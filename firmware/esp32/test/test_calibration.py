"""Drive DP 121 through the production Device, report filter, and on-disk config."""
from test_outbox_storage import run_host_test


WIRE = r"""
#pragma once
#include <cctype>
#define IRAM_ATTR
constexpr int LOW=0, HIGH=1;
inline int digitalRead(int) { return LOW; }
inline void digitalWrite(int, int) {}
inline bool isDigit(char ch) { return std::isdigit(ch); }
inline uint32_t millis() { return 1000; }
"""

TEST = r"""
#include "device.h"
#include "dp.h"
#include "reporter.h"
#include "LittleFS.h"
#include <sys/stat.h>

int stat(const char* path, struct stat* out) {
  auto it = disk.find(strchr(path+1, '/'));
  if (it == disk.end()) { errno=ENOENT; return -1; }
  out->st_size = it->second.size(); return 0;
}
int raw = 0;
int Hardware::adc(uint8_t ch) { return ch == 7 ? raw : 2000; }
void Hardware::setPump(bool) {}
void Hardware::setDrain(bool) {}
void Hardware::setValve(uint8_t, bool) {}
void Hardware::setFill(bool) {}
void Hardware::allOff() { _pcfOk = true; }
uint32_t Hardware::takePulses() { return 0; }
float Hardware::flowLpm() const { return 0; }
void Plants::begin(fs::FS&) {}
bool Plants::command(const String&) { return false; }
namespace dp {
void putString(JsonObject o,const char* key,const String& val) {o[key]=val;}
void putNumber(JsonObject,const char*,double) {}
void putBool(JsonObject,const char*,bool) {}
void putEnum(JsonObject,const char*,const char*) {}
void putBitmap(JsonObject,const char*,const char* const*,size_t) {}
void putRaw(JsonObject,const char*,const uint8_t*,size_t) {}
}

int main() {
  Hardware hw;
  Config cfg;
  const char* path = "/state.json";
  Device device(hw, cfg, LittleFS, path);
  device.begin();
  Reporter reporter;
  auto send = [&](const String& cmd) {
    String error;
    assert(device.applyDp("wizard",0,false,cmd,0,0,error));
    JsonDocument changed, packet, state;
    assert(device.report(changed.to<JsonObject>(), false));
    reporter.filter(changed.as<JsonObjectConst>(), 1, false, packet.to<JsonObject>());
    assert(!deserializeJson(state,packet["wizard_state"].as<const char*>()));
    return state;
  };
  for (int ch=1; ch<=8; ++ch) {
    char cmd[100];
    snprintf(cmd,sizeof(cmd),R"({"op":"manual","ch":%d,"min":%d,"max":%d,"req":%d})",
             ch,1000+ch,3000+ch,ch);
    auto state = send(cmd);
    assert(state["ch"]==ch && state["ok"]==true && state["req"]==ch);
  }
  Config reloaded;
  assert(reloaded.load(LittleFS,path));
  for (int ch=1; ch<=8; ++ch) {
    assert(reloaded.channels[ch-1].minVal==1000+ch && reloaded.channels[ch-1].maxVal==3000+ch);
  }
  auto before = disk.at(path);
  failWrite="/state.json.tmp";
  auto failed = send(R"({"op":"manual","ch":8,"min":900,"max":3300,"req":70})");
  assert(failed["ok"]==false && failed["err"]=="storage" && failed["req"]==70);
  assert(disk.at(path)==before && cfg.channels[7].minVal==1008 && cfg.channels[7].maxVal==3008);

  auto start = send(R"({"op":"calib","ch":8,"step":"start","req":4294967295})");
  assert(start["step"]=="wet" && start["req"]==UINT32_MAX);
  assert(send(R"({"op":"calib","ch":7,"step":"cancel","req":71})")["err"]=="bad_step");
  const char* next = R"({"op":"calib","step":"next"})"; // old panel, no req
  for (int i=0; i<2; ++i) {
    auto state = send(next);
    assert(state["step"]=="wet" && state["err"]=="sensor" && state["req"].isNull());
  }
  raw=800;
  assert(send(next)["step"]=="dry");
  auto delayed = send(R"({"op":"calib","ch":8,"step":"next","from":"wet","req":72})");
  assert(delayed["err"]=="bad_step" && delayed["step"]=="dry" && delayed["req"]==72);
  raw=3600;
  assert(send(next)["step"]=="finish");
  auto finish = send(R"({"op":"calib","step":"finish"})");
  assert(finish["err"]=="storage" && finish["ok"]==false && cfg.channels[7].minVal==1008);
  assert(disk.at(path)==before);
  failWrite.clear();
  assert(send(R"({"op":"calib","ch":8,"step":"start"})")["step"]=="wet");
  raw=800; assert(send(next)["step"]=="dry");
  raw=3600; assert(send(next)["step"]=="finish");
  assert(send(R"({"op":"calib","step":"finish"})")["ok"]==true);
  assert(reloaded.load(LittleFS,path));
  assert(reloaded.channels[7].minVal==800 && reloaded.channels[7].maxVal==3600);
  auto equal = send(R"({"op":"manual","ch":8,"min":2000,"max":2000})");
  assert(equal["err"]=="range" && cfg.channels[7].minVal==800 && cfg.channels[7].maxVal==3600);
  assert(send(R"({"op":"manual","ch":8,"min":901,"max":900})")["ok"]==true);
  assert(send(R"({"op":"manual","ch":8,"min":3300,"max":900})")["ok"]==true);
  uint32_t seconds=1800000000;
  uint32_t uptime=0;
  auto sample = [&](int value) {
    raw=value;
    device.tick(uptime+=60000,seconds+=60);
  };
  for (int i=0; i<3; ++i) sample(2000); // inside the reversed interval
  assert(cfg.channels[7].minVal==3300 && cfg.channels[7].maxVal==900);
  for (int i=0; i<3; ++i) sample(3500);
  assert(cfg.channels[7].minVal==3515 && cfg.channels[7].maxVal==900);
  for (int i=0; i<3; ++i) sample(700);
  assert(cfg.channels[7].minVal==3515 && cfg.channels[7].maxVal==685);
  assert(reloaded.load(LittleFS,path));
  assert(reloaded.channels[7].minVal==3515 && reloaded.channels[7].maxVal==685);
  std::puts("PASS: 8 channels, reload, repeated replies, stale steps, failed calibration storage");
}
"""


def test_calibration():
    run_host_test(("device", "reporter", "flowmon", "config", "storage"), TEST, {"Wire.h": WIRE})


if __name__ == "__main__":
    test_calibration()
