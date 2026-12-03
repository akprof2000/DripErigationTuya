#pragma once
#include <stdint.h>

// Each ATOP operation has its own retry budget, so a failed status report cannot
// starve the update request. Repeated MQTT notifications coalesce during backoff.
enum class OtaJob : uint8_t { Version, Applied, Requested, Silent, None };

class OtaSchedule {
 public:
  void add(OtaJob job, uint32_t now) {
    auto& slot = _slots[static_cast<unsigned>(job)];
    if (!slot.pending) slot = {now, 0, true};
  }

  OtaJob next(uint32_t now, bool canReportApplied, bool canDownload) const {
    for (unsigned i = 0; i < static_cast<unsigned>(OtaJob::None); ++i) {
      const auto job = static_cast<OtaJob>(i);
      if (job == OtaJob::Applied && !canReportApplied) continue;
      if ((job == OtaJob::Requested || job == OtaJob::Silent) && !canDownload) continue;
      const auto& slot = _slots[i];
      if (slot.pending && static_cast<int32_t>(now - slot.at) >= 0) return job;
    }
    return OtaJob::None;
  }

  void done(OtaJob job) { _slots[static_cast<unsigned>(job)].pending = false; }

  // Four actual attempts, with 5/10/20 seconds between attempts.
  unsigned failed(OtaJob job, uint32_t now) {
    auto& slot = _slots[static_cast<unsigned>(job)];
    if (++slot.failures >= 4) {
      slot.pending = false;
      return 0;
    }
    const unsigned seconds = 5u << (slot.failures - 1);
    slot.at = now + seconds * 1000;
    return seconds;
  }

 private:
  struct Slot { uint32_t at; uint8_t failures; bool pending; };
  Slot _slots[static_cast<unsigned>(OtaJob::None)]{};
};
