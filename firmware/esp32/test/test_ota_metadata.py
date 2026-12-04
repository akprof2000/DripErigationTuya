"""Run after PlatformIO has installed ArduinoJson: python test/test_ota_metadata.py.

Compiles the production OTA state machine on the host with a fake clock, device
storage and Tuya transport. The download spy stands in for flash writes.
"""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

PROJECT = Path(__file__).resolve().parents[1]
STUBS = {
    "Arduino.h": r'''
#pragma once
#include <string>
#include <vector>
#include <cstdio>
using String = std::string;
extern unsigned long clockMs;
inline uint32_t millis() { return clockMs; }
struct MockEsp { unsigned getFreeHeap() {return 100000;} unsigned getMaxAllocHeap(){return 50000;} };
inline MockEsp ESP;
''',
    "tuya.h": r'''
#pragma once
#include "Arduino.h"
#include <ArduinoJson.h>
#include <functional>
struct Tuya {
  std::function<bool(const char*,JsonObjectConst,JsonDocument&,String&)> call;
  bool atopDev(const char* api,const char*,JsonObjectConst d,JsonDocument& res,String& err){return call(api,d,res,err);}
  bool publish(int,JsonObjectConst){return true;}
};
''',
    "storage.h": r'''
#pragma once
#include "Arduino.h"
extern String saved;
inline bool failRead=false;
struct MockFs { bool remove(const char*) {saved.clear();return true;} };
inline MockFs fs;
inline auto& cfgFs() { return fs; }
enum class FileStatus { Missing, Present, Error };
inline bool recoverFile(MockFs&,const char*) {return true;}
inline FileStatus fileStatus(MockFs&,const char*,size_t* size) {
  *size=saved.size();return saved.empty()?FileStatus::Missing:FileStatus::Present;
}
inline String readFile(MockFs&,const char*) {return failRead?String():saved;}
inline bool writeJsonFile(MockFs&,const char*,const JsonDocument& d){saved.clear();serializeJson(d,saved);return true;}
''',
    "log.h": r'''
#pragma once
#define LOG_I(...) ((void)0)
#define LOG_W(...) ((void)0)
#define LOG_E(...) ((void)0)
''',
    "esp_ota_ops.h": r'''
#pragma once
using esp_err_t=int;
constexpr int ESP_OK=0;
extern int markResult;
inline int esp_ota_mark_app_valid_cancel_rollback() { return markResult; }
''',
}

TEST = r'''
#include "ota.h"
#include "storage.h"
#include <cassert>
#include <iostream>
unsigned long clockMs=0; int markResult=0; String saved; std::vector<String> downloads;
void Ota::run(JsonObjectConst info) {downloads.push_back(info["version"].as<String>());}
constexpr auto V="tuya.device.versions.update", S="tuya.device.upgrade.silent.get", Q="tuya.device.upgrade.get", A="tuya.device.upgrade.status.update";
struct Rig {
  Tuya cloud;
  Ota ota{cloud,"1.1.16"};
  bool free=false, claimed=false;
  String fail,offer;
  std::vector<String> calls;
  std::vector<int> statuses;
  Rig() {
    cloud.call=[this](const char* api,JsonObjectConst data,JsonDocument& res,String& err){
      assert(claimed && free);
      calls.push_back(api);
      if (api==fail) {err="TLS allocation";return false;}
      if (String(api)==A) statuses.push_back(data["upgradeStatus"].as<int>());
      if (String(api)==V) assert(data["versions"].as<String>().find("1.1.16")!=String::npos);
      if ((String(api)==Q || String(api)==S) && !offer.empty()) {res["httpsUrl"]="https://example/image";res["version"]=offer;}
      return true;
    };
    ota.networkReady=[this](){claimed=true;return free;};
    ota.releaseNetwork=[this](){assert(claimed);claimed=false;};
  }
  void tick(bool up=true,bool valid=false) { ota.tick(up,valid); }
  void push() {JsonDocument d;d["firmwareType"]=0;ota.onProtocol(15,d.as<JsonObjectConst>());}
};
int main(){
  {Rig r; r.ota.onConnected(); r.push(); r.tick(); assert(r.claimed && r.calls.empty());
   r.tick(false); assert(!r.claimed); r.free=true;r.fail=Q;
   r.tick();r.tick();assert(!r.claimed);r.push();r.tick();r.tick();
   assert((r.calls==std::vector<String>{V,Q,S}));assert(!r.claimed);
   clockMs=4999;r.tick();assert(r.calls.size()==3);clockMs=5000;r.tick();
   assert(r.calls.size()==4 && !r.claimed);clockMs=15000;r.tick();clockMs=35000;r.tick();
   assert(r.calls.size()==6 && !r.claimed);clockMs+=100000;r.tick();assert(r.calls.size()==6);}
  {Rig r; r.free=true;r.offer="1.1.17";r.push();r.tick();r.push();r.tick();
   assert((downloads==std::vector<String>{"1.1.17"}));r.offer="1.1.16";r.push();r.tick();assert(downloads.size()==1);
   r.offer="1.1.17";clockMs+=29999;r.push();r.tick();assert(downloads.size()==1);
   clockMs+=1;r.ota.onConnected();r.tick();r.tick();assert(downloads.size()==1);
   r.push();r.tick();assert(downloads.size()==2);}
  {saved=R"({"version":"1.1.16","type":0})";Rig r;r.free=true;r.ota.onConnected();r.tick();r.tick();
   assert(!r.claimed && r.statuses.empty() && !saved.empty());r.tick(true,true);
   assert((r.statuses==std::vector<int>{3}) && saved.empty());}
  {saved=R"({"version":"1.1.18","type":0})";Rig r;r.free=true;r.offer="1.1.18";r.ota.onConnected();
   r.tick();r.tick();r.tick();assert((r.statuses==std::vector<int>{4}) && downloads.size()==2);
   assert(saved.find("failureReported")!=String::npos);}
  {Rig r;r.free=true;r.offer="1.1.18";r.ota.onConnected();r.tick();r.tick();r.tick();
   assert(r.statuses.empty() && downloads.size()==2 && !r.claimed);
   clockMs+=60000;r.push();r.tick();assert(downloads.size()==2);}
  {markResult=1;assert(!Ota::confirm());markResult=0;assert(Ota::confirm());}
  {saved=R"({"version":"1.1.18","type":0,"failureReported":true})";failRead=true;
   Rig r;r.free=true;r.offer="1.1.18";r.ota.onConnected();r.push();r.tick();
   clockMs+=5000;r.tick();assert(r.calls.empty());failRead=false;clockMs+=5000;
   r.tick();r.tick();r.tick();assert(r.calls.size()==3 && downloads.size()==2);}
  {OtaSchedule s; s.add(OtaJob::Requested,0xfffffff0u);assert(s.failed(OtaJob::Requested,0xfffffff0u)==5);
   assert(s.next(1000,true,true)==OtaJob::None);assert(s.next(4984,true,true)==OtaJob::Requested);}
  std::cout<<"PASS: metadata TLS gating, offline release, independent and bounded retries, duplicate offers, confirmed install, persistent rollback, failed boot validation, millis wrap"<<std::endl;
}
'''

def run_test():
    library = PROJECT / ".pio/libdeps/esp32dev/ArduinoJson/src"
    if not library.is_dir():
        raise SystemExit("Run PlatformIO in the firmware directory to install ArduinoJson.")
    compiler = os.environ.get("CXX") or shutil.which("cl") or shutil.which("c++") or shutil.which("g++")
    vcvars = None
    if not compiler and os.name == "nt":
        finder = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
        if finder.is_file():
            found = subprocess.check_output(
                [finder, "-latest", "-products", "*", "-find", "VC/Auxiliary/Build/vcvars64.bat"],
                text=True,
            ).strip()
            if found:
                compiler, vcvars = "cl", found
    if not compiler:
        raise SystemExit("Set CXX to a host C++17 compiler.")
    with tempfile.TemporaryDirectory() as folder:
        temp = Path(folder)
        for name, content in STUBS.items():
            (temp / name).write_text(content, encoding="utf-8")
        # ota.h includes tuya.h relative to itself. Place an unchanged copy next to the mocks.
        shutil.copyfile(PROJECT / "include/ota.h", temp / "ota.h")
        (temp / "test.cpp").write_text(TEST, encoding="utf-8")
        includes = [temp, PROJECT / "include", library]
        sources = [str(PROJECT / "src/ota_metadata.cpp"), "test.cpp"]
        if Path(compiler).stem.lower() == "cl":
            command = [compiler, "/nologo", "/utf-8", "/EHsc", "/std:c++17",
                       *("/I" + str(i) for i in includes), *sources, "/Fe:tests.exe"]
            if vcvars:
                script = temp / "build.cmd"
                script.write_text(f'@echo off\ncall "{vcvars}" >nul || exit /b 1\n'
                                  + subprocess.list2cmdline(command) + "\n", encoding="utf-8")
                command = [os.environ["COMSPEC"], "/d", "/c", "build.cmd"]
        else:
            command = [compiler, "-std=c++17", *("-I" + str(i) for i in includes),
                       *sources, "-o", "tests.exe"]
        subprocess.run(command, cwd=temp, check=True)
        subprocess.run([str(temp / "tests.exe")], cwd=temp, check=True)


if __name__ == "__main__":
    run_test()
