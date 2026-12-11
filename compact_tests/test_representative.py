"""
Representative 640 MiB project test.

Builds three embedded PCM recordings (192/256/192 MiB), deletes the middle
one, then runs the full workflow while measuring real disk allocation:

* reclaimed space must be at least 224 MiB,
* extra peak allocation over the pre-operation AAF must stay under 48 MiB,
* review sessions keep reading exact bytes from arbitrary positions while a
  compaction and two renames are in progress,
* the post-compaction path stays a regular file pyaaf2 can open.
"""
import os
import shutil
import subprocess
import sys
import threading
import time

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/src")

import aaf2
from compact import open_project
from compact_tests.build_helpers import (
    build_three_recordings,
    expected_bytes,
    delete_middle_recording,
)
from compact_tests.disk_monitor import allocated

MIB = 1024 * 1024
SIZES = [192 * MIB, 256 * MIB, 192 * MIB]
SANDBOX = "/workspace/sandbox_rep"
PATH = os.path.join(SANDBOX, "rep.aaf")

RECLAIM_REQUIRED = 224 * MIB
PEAK_BUDGET = 48 * MIB


class PeakSampler(threading.Thread):
    def __init__(self, path, interval=0.01):
        super().__init__(daemon=True)
        self.path = path
        self.interval = interval
        self.peak = 0
        self._stop_event = threading.Event()

    def run(self):
        while not self._stop_event.is_set():
            try:
                value = allocated(self.path)
                if value > self.peak:
                    self.peak = value
            except FileNotFoundError:
                pass
            self._stop_event.wait(self.interval)

    def stop(self):
        self._stop_event.set()


class Reviewer(threading.Thread):
    """Continuously reads essence at arbitrary positions through a snapshot."""

    def __init__(self, session, mob_id, index, size, stop_event):
        super().__init__(daemon=True)
        self.session = session
        self.mob_id = mob_id
        self.index = index
        self.size = size
        self.stop_event = stop_event
        self.reads = 0
        self.errors = []

    def run(self):
        # pseudo-random but deterministic sample positions
        state = 1234567
        while not self.stop_event.is_set():
            state = (1103515245 * state + 12345) & 0x7FFFFFFF
            offset = state % max(1, self.size - 4096)
            length = 1 + (state % 4096)
            try:
                got = self.session.read_essence(
                    self.mob_id, offset, length
                )
                want = expected_bytes(
                    0, self.index, offset, length, self.size
                )
                if got != want:
                    self.errors.append("mismatch at %d" % offset)
                    return
                self.reads += 1
            except Exception as exc:  # noqa: BLE001
                self.errors.append(repr(exc))
                return


def main():
    shutil.rmtree(SANDBOX, ignore_errors=True)
    os.makedirs(SANDBOX)

    t0 = time.time()
    meta = build_three_recordings(PATH, SIZES)
    print("built 640 MiB project in %.1fs" % (time.time() - t0))
    delete_middle_recording(PATH)

    baseline = allocated(PATH)
    print("baseline allocation: %.2f MiB" % (baseline / MIB))

    project = open_project(PATH)

    # sessions opened before any operation, kept until the very end
    s_before = project.open_session()
    stop0 = threading.Event()
    stop2 = threading.Event()
    reviewer0 = Reviewer(s_before, meta[0], 0, SIZES[0], stop0)
    reviewer2 = Reviewer(s_before, meta[2], 2, SIZES[2], stop2)

    sampler = PeakSampler(PATH)
    sampler.start()
    reviewer0.start()
    reviewer2.start()
    time.sleep(0.2)

    # first confirmed rename while reviews run
    project.rename(meta[0], "take-one-corrected")
    s_between = project.open_session()

    t0 = time.time()
    project.compact()
    print("compaction #1 in %.1fs" % (time.time() - t0))

    # second rename confirmed between two renames' sessions, then compact
    project.rename(meta[2], "take-two-corrected")
    project.compact()
    print("compaction #2 done")

    # let reviewers do more reads across the fully compacted state
    time.sleep(0.5)
    stop0.set()
    stop2.set()
    reviewer0.join()
    reviewer2.join()
    peak = sampler.peak
    sampler.stop()
    sampler.join()

    assert not reviewer0.errors, reviewer0.errors[:3]
    assert not reviewer2.errors, reviewer2.errors[:3]
    print("reviewers: %d and %d exact reads during operations"
          % (reviewer0.reads, reviewer2.reads))

    final = allocated(PATH)
    reclaimed = baseline - final
    extra_peak = peak - baseline
    print("final allocation:   %.2f MiB" % (final / MIB))
    print("reclaimed:          %.2f MiB (need >= %d)"
          % (reclaimed / MIB, RECLAIM_REQUIRED // MIB))
    print("extra peak:         %.2f MiB (must be < %d)"
          % (extra_peak / MIB, PEAK_BUDGET // MIB))

    assert reclaimed >= RECLAIM_REQUIRED, "not enough space reclaimed"
    assert extra_peak < PEAK_BUDGET, "disk peak budget exceeded"

    # session name snapshots
    assert s_before.name(meta[0]) == "rec0"
    assert s_before.name(meta[2]) == "rec2"
    assert s_between.name(meta[0]) == "take-one-corrected"
    s_after = project.open_session()
    assert s_after.name(meta[0]) == "take-one-corrected"
    assert s_after.name(meta[2]) == "take-two-corrected"

    # old sessions still read exact bytes end to end
    for mob_id, idx in ((meta[0], 0), (meta[2], 2)):
        got = s_before.read_all_essence(mob_id)
        want = expected_bytes(0, idx, 0, SIZES[idx], SIZES[idx])
        assert got == want, "full essence mismatch for rec%d" % idx
    print("pre-compaction sessions still byte-exact after everything")

    # regular file, pyaaf2 opens, deleted recording stays gone
    assert os.path.isfile(PATH) and not os.path.islink(PATH)
    with aaf2.open(PATH, "rb") as f:
        names = sorted(m.name for m in f.content.mobs)
        assert names == ["take-one-corrected", "take-two-corrected"]
        assert all(
            f.content.essencedata.get(m.mob_id) is not None
            for m in f.content.mobs
        )
    print("regular file opens via pyaaf2; deleted recording absent")

    project.close()
    print("ALL REPRESENTATIVE TESTS PASSED")


if __name__ == "__main__":
    main()
