"""Compile the production queue, storage and irrigation config against a fault-injecting filesystem."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

PROJECT = Path(__file__).resolve().parents[1]
STUBS = {
    "Arduino.h": r"""
#pragma once
#include <algorithm>
#include <cassert>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cmath>
#include <map>
#include <string>
class String : public std::string {
 public:
  using std::string::string;
  using std::string::operator=;
  String(std::string s) : std::string(std::move(s)) {}
  bool isEmpty() const {return empty();}
  size_t write(uint8_t c) {push_back(char(c)); return 1;}
  size_t write(const uint8_t* data,size_t n) {append((const char*)data,n); return n;}
  int lastIndexOf(char c) const {return int(rfind(c));}
  String substring(size_t start, size_t end=npos) const {return substr(start,end-start);}
  long toInt() const {return std::atol(c_str());}
  bool reserve(size_t n) {std::string::reserve(n); return true;}
  bool concat(const char* p) {append(p); return true;}
  bool concat(const char* p,size_t n) {assert(p[n]=='\0'); append(p,n); return true;}
};
inline String operator+(const String& s, int n) {return std::string(s) + std::to_string(n);}
inline String operator+(const String& s, const char* tail) {return std::string(s) + tail;}
inline String operator+(const char* head, const String& s) {return head + std::string(s);}
inline void delay(unsigned) {}
""",
    "ArduinoJson.h": r"""
#pragma once
#include "Arduino.h"
inline bool denyJsonMemory = false;
inline void* jsonMalloc(size_t size) {return denyJsonMemory ? nullptr : std::malloc(size);}
#define malloc jsonMalloc
#include <ArduinoJson/Memory/Allocator.hpp>
#undef malloc
#include <ArduinoJson.hpp>
using namespace ArduinoJson;
""",
    "FS.h": r"""
#pragma once
#include "Arduino.h"
#define FILE_READ "r"
#define FILE_WRITE "w"
inline std::map<std::string, std::string> disk;
inline std::string failWrite, failRename, failRead;
inline size_t writeBudget = 0, readBudget = 0;
struct File {
  std::string path;
  size_t pos = 0;
  explicit operator bool() const {return !path.empty();}
  bool isDirectory() const {return false;}
  size_t size() const {return disk.at(path).size();}
  size_t position() const {return pos;}
  void close() {path.clear();}
  bool seek(size_t n) {pos=n; return n<=size();}
  size_t read(uint8_t* buf,size_t n) {
    n=std::min(n,size()-pos);
    if (path==failRead) {n=std::min(n,readBudget); readBudget-=n;}
    memcpy(buf,disk[path].data()+pos,n); pos+=n; return n;
  }
  int read() {uint8_t c; return read(&c,1)==1 ? c : -1;}
  size_t write(const uint8_t* buf,size_t n) {
    if(path==failWrite) {n=std::min(n,writeBudget); writeBudget-=n;}
    disk[path].replace(pos,n,(const char*)buf,n); pos+=n; return n;
  }
  size_t write(uint8_t c) {return write(&c,1);}
};
namespace fs {
struct FS {
  File open(const char* path,const char* mode=FILE_READ) {
    if (mode[0]=='r' && !disk.count(path)) return {};
    if(mode[0]=='w') disk[path].clear();
    return {path,mode[0]=='a' ? disk[path].size() : 0};
  }
  bool rename(const char* from,const char* to) {
    if (!disk.count(from) || disk.count(to) || failRename==from) return false;
    disk[to]=disk[from]; disk.erase(from); return true;
  }
  bool remove(const char* path) {return disk.erase(path)!=0;}
  bool mkdir(const char*) {return true;}
}; }
""",
    "LittleFS.h": r"""
#pragma once
#include "FS.h"
struct Flash : fs::FS {
  bool begin(bool,const char*) {return true;}
  size_t usedBytes() {return 0;} size_t totalBytes() {return 0;}
};
inline Flash LittleFS;
""",
    "SD.h": r"""
#pragma once
#include "FS.h"
#define CARD_NONE 0
struct Sd : fs::FS {
  bool begin(int,int,int,const char*,int,bool) {return false;}
  void end() {} int cardType() {return 0;} size_t cardSize() {return 0;}
};
inline Sd SD;
""",
    "SPI.h": "inline int SPI;",
    "sys/stat.h": r"""
#pragma once
#include <stddef.h>
struct stat {size_t st_size;};
int stat(const char* path, struct stat* out);
""",
    "log.h": "#pragma once\n#define LOG_I(...)\n#define LOG_W(...)\n#define LOG_E(...)\n#define LOG_D(...)",
}
TEST = r"""
#include "config.h"
#include "outbox.h"
#include "storage.h"
#include "LittleFS.h"
#include <sys/stat.h>
#include <vector>
int stat(const char* path, struct stat* out) {
  auto it=disk.find(strchr(path+1,'/'));
  if (it==disk.end()) {errno=ENOENT; return -1;}
  out->st_size=it->second.size(); return 0;
}
int main() {
  const char* path="/pending.jsonl";
  Outbox q(LittleFS,path);
  q.begin();
  JsonDocument packet;
  for (int i=1; i<=3; ++i) {packet["124"]=i; assert(q.put(packet.as<JsonObjectConst>(),100+i));}
  const auto original=disk.at(path);
  denyJsonMemory=true;
  auto accept=[](JsonObjectConst,unsigned){return true;};
  assert(q.flush(accept,110)==0 && disk.at(path)==original && q.count()==3);
  denyJsonMemory=false;
  std::vector<int> received;
  auto receive=[&](JsonObjectConst d,unsigned t) {
    received.push_back(d["124"].as<int>()); assert(t==0); return true;
  };
  assert(q.flush([&](JsonObjectConst d,unsigned t){
    bool ok=receive(d,t); denyJsonMemory=true; return ok;
  },110)==1);
  denyJsonMemory=false;
  assert(q.count()==2 && disk.at(path)==original.substr(original.find('\n')+1));
  assert(q.flush(receive,110)==2 && !disk.count(path));
  assert((received==std::vector<int>{1,2,3}));

  // Interrupted delivery, short write and failed rename keep all records recoverable.
  auto stopAfterFirst=[](JsonObjectConst d,unsigned){return d["124"]==1;};
  for (bool badRename : {false,true}) {
    disk[path]=original;
    q.begin();
    if (badRename) failRename=std::string(path)+".tmp";
    else {failWrite=std::string(path)+".tmp"; writeBudget=5;}
    assert(q.flush(stopAfterFirst,110)==1 && disk.at(path)==original);
    failRename.clear(); failWrite.clear();
    assert(q.flush(accept,110)==3 && !disk.count(path));
  }
  disk[path]=std::string(600000,'x')+"\n"+original;
  q.begin();
  assert(q.count()==4 && q.put(packet.as<JsonObjectConst>(),104));
  assert(q.count()==4 && disk.at(path).size()<256);
  assert(q.flush(accept,110)==4);
  disk[path]="{\"dps\":";  // torn append without a newline
  q.begin();
  assert(q.put(packet.as<JsonObjectConst>(),104));
  assert(q.flush(accept,110)==1 && q.count()==0);
  disk[path]=original; q.begin(); failRead=path; readBudget=3;
  assert(q.flush(accept,110)==0 && disk.at(path)==original);
  failRead.clear();
  assert(q.flush(accept,110)==3);

  // Replacement on FAT and recovery on the next open after a power cut.
  const char* state="/state.json";
  disk["/small"]=std::string(343,'x');
  assert(readFile(LittleFS,"/small").size()==343);
  failRead="/small"; readBudget=129;
  assert(readFile(LittleFS,"/small").empty());
  failRead.clear();
  Config cfg;
  assert(!cfg.load(LittleFS,state));
  cfg.channels[0].name="My bed";
  assert(cfg.save(LittleFS,state)); const auto good=disk.at(state);
  failWrite=std::string(state)+".tmp"; writeBudget=7;
  cfg.channels[0].name="New name";
  assert(!cfg.save(LittleFS,state) && disk.at(state)==good);
  failWrite.clear();
  disk[std::string(state)+".bak"]=good; disk.erase(state);
  assert(cfg.load(LittleFS,state) && cfg.channels[0].name=="My bed");
  denyJsonMemory=true;
  assert(!cfg.load(LittleFS,state)); denyJsonMemory=false;
  assert(!cfg.save(LittleFS,state) && disk.at(state)==good);
  assert(cfg.load(LittleFS,state) && cfg.channels[0].name=="My bed");
  std::puts("PASS: outbox parse OOM, retry order, short I/O, FAT recovery, bounded trim, torn append, config protection");
}
"""

def run_host_test(sources, test_source, extra_stubs=None):
    library = PROJECT / ".pio/libdeps/esp32dev/ArduinoJson/src"
    if not library.is_dir():
        raise RuntimeError("Install PlatformIO project dependencies first.")
    compiler = os.environ.get("CXX") or shutil.which("cl") or shutil.which("c++")
    vcvars = None
    if not compiler and os.name == "nt":
        vswhere = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
        vcvars = subprocess.check_output(
            [str(vswhere), "-latest", "-products", "*", "-find", "VC/Auxiliary/Build/vcvars64.bat"],
            text=True,
        ).strip()
        if vcvars:
            compiler = "cl"
    if not compiler:
        raise RuntimeError("Set CXX to a host C++17 compiler.")
    with tempfile.TemporaryDirectory() as folder:
        temp = Path(folder)
        for name, content in {**STUBS, **(extra_stubs or {}), "test.cpp": test_source}.items():
            dest = temp / name
            dest.parent.mkdir(exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        includes = [temp, PROJECT / "include", library]
        sources = [str(PROJECT / "src" / (name + ".cpp")) for name in sources]
        if Path(compiler).stem.lower() == "cl":
            command = [compiler, "/nologo", "/utf-8", "/EHsc", "/std:c++17",
                       *("/I" + str(i) for i in includes), *sources, "test.cpp", "/Fe:test.exe"]
            if vcvars:
                (temp / "build.cmd").write_text(
                    f'@call "{vcvars}" >nul || exit /b 1\n' + subprocess.list2cmdline(command), encoding="utf-8"
                )
                command = [os.environ["COMSPEC"], "/d", "/c", "build.cmd"]
        else:
            command = [compiler, "-std=c++17", *("-I" + str(i) for i in includes), *sources, "test.cpp", "-o", "test.exe"]
        subprocess.run(command, cwd=temp, check=True)
        subprocess.run([str(temp / "test.exe")], cwd=temp, check=True)


def test_outbox_storage():
    run_host_test(("storage", "outbox", "config"), TEST)


if __name__ == "__main__":
    test_outbox_storage()
