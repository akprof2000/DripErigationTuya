#pragma once

namespace soil {
// The existing 12-bit ADC rail margins apply independently to each mux input.
constexpr bool validRaw(int raw) { return raw > 20 && raw < 4075; }

inline int percent(int raw, int wet, int dry, int margin) {
  int from = dry + margin, to = wet - margin;
  if (!validRaw(raw) || from == to || wet == dry) return -1;
  int value = (raw - from) * 100 / (to - from);
  return value < 0 ? 0 : (value > 100 ? 100 : value);
}

enum class Demand { Unavailable, Open, Close, Hold };

inline Demand demand(int percent, int border, int delta) {
  if (percent < 0) return Demand::Unavailable;
  if (percent < border - delta) return Demand::Open;
  if (percent > border + delta) return Demand::Close;
  return Demand::Hold;
}
}
