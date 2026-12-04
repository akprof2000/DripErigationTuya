#include "soil_reading.h"
#include <cassert>
#include <initializer_list>

int main() {
  using namespace soil;
  for (int raw : {-1, 0, 20, 4075, 4095}) {
    assert(!validRaw(raw));
    assert(percent(raw, 1015, 3240, 15) == -1);
  }
  assert(validRaw(21) && validRaw(4074));
  assert(percent(3300, 1015, 3240, 15) == 0);
  assert(percent(995, 1015, 3240, 15) == 100);
  assert(percent(2000, 2000, 2000, 0) == -1);
  assert(percent(900, 930, 900, 15) == 25);
  assert(percent(930, 930, 900, 15) == 75);
  assert(percent(915, 930, 900, 15) == 50);
  assert(percent(915, 900, 930, 15) == 50);
  assert(demand(-1, 60, 5) == Demand::Unavailable);
  assert(demand(0, 60, 5) == Demand::Open);
  assert(demand(55, 60, 5) == Demand::Hold);
  assert(demand(65, 60, 5) == Demand::Hold);
  assert(demand(66, 60, 5) == Demand::Close);
}
