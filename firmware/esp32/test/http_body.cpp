#include "http_body.h"
#include <algorithm>
#include <cassert>
#include <cstring>
#include <string>

struct Reply {
  std::string wire, body;
  size_t pos = 0;
  int eof = -1;
  size_t capacity = 16384;
  size_t readSize = 19;

  bool read(int32_t length, bool chunked = false) {
    return !readHttpBody(length, chunked, [&](uint8_t* out, size_t want) -> int {
      if (pos == wire.size()) return eof;
      size_t n = std::min({want, wire.size() - pos, readSize});
      memcpy(out, wire.data() + pos, n);
      pos += n;
      return int(n);
    }, [&](const uint8_t* data, size_t n) {
      assert(data[n] == 0);  // WString::concat reads this terminator in the pinned ESP32 core
      if (body.size() + n > capacity) return false;
      body.append(reinterpret_cast<const char*>(data), n);
      return true;
    });
  }
};

int main() {
  Reply small{"4;ext=a\r\nTUYA\r\n2 \t;foo\r\nOK\r\n0\r\n\r\n"};
  small.capacity = 6;
  assert(small.read(-1, true) && small.body == "TUYAOK");
  for (bool chunked : {false, true}) {
    std::string body(16384, 'x');
    Reply max{chunked ? "4000\r\n" + body + "\r\n0\r\n" : body};
    max.readSize = 256;
    assert(max.read(-1, chunked) && max.body == body);
    Reply over{chunked ? "4001\r\n" : body + "x"};
    assert(!over.read(-1, chunked));
    Reply fail{chunked ? "2\r\nx" : "x"};
    assert(!fail.read(2, chunked));
    Reply noMemory{chunked ? "1\r\nx\r\n0\r\n" : "x"};
    noMemory.capacity = 0;
    assert(!noMemory.read(-1, chunked));
  }
  Reply known{"1234extra"};
  assert(known.read(4) && known.body == "1234" && known.pos == 4);
  Reply oversized{""};
  assert(!oversized.read(16385) && !oversized.pos);
  Reply timeout{"x"};
  timeout.eof = 0;
  assert(!timeout.read(-1));
  for (const char* malformed : {"", "oops\r\n", "1\r\naX", "1\r\na\r\n", "ffffffffffff\r\n"}) {
    Reply invalid{malformed};
    assert(!invalid.read(-1, true));
  }
  Reply cumulative{"4000\r\n" + std::string(16384, 'x') + "\r\n1\r\n"};
  assert(!cumulative.read(-1, true) && cumulative.body.size() == 16384);
}
