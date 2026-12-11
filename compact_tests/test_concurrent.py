"""
Concurrent rename + compact + review reads, all with long-lived sessions.

Models the brief's workflow: review sessions opened before compaction stay
open; the editor confirms two name corrections (one while a compaction is
running); a session opened between the two renames observes exactly the name
it opened with; a session opened after both sees both new names.
"""
import os
import shutil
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

MIB = 1024 * 1024
SIZES = [8 * MIB, 6 * MIB, 8 * MIB]
SANDBOX = "/workspace/sandbox_conc"
PATH = os.path.join(SANDBOX, "c.aaf")


def main():
    shutil.rmtree(SANDBOX, ignore_errors=True)
    os.makedirs(SANDBOX)
    meta = build_three_recordings(PATH, SIZES)
    delete_middle_recording(PATH)

    project = open_project(PATH)
    before = project.open_session()          # before any correction

    errors = []
    stop = threading.Event()

    def reviewer(session, mid, idx):
        st = 11
        while not stop.is_set():
            st = (1103515245 * st + 12345) & 0x7FFFFFFF
            off = st % (SIZES[idx] - 4096)
            n = 1 + (st % 2048)
            try:
                got = session.read_essence(mid, off, n)
                want = expected_bytes(0, idx, off, n, SIZES[idx])
                if got != want:
                    errors.append("byte mismatch rec%d" % idx)
                    return
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))
                return

    readers = [
        threading.Thread(target=reviewer, args=(before, meta[0], 0)),
        threading.Thread(target=reviewer, args=(before, meta[2], 2)),
    ]
    for t in readers:
        t.start()

    # first correction confirmed
    project.rename(meta[0], "name-A")
    between = project.open_session()        # after rename 1, before rename 2
    assert between.name(meta[0]) == "name-A"
    assert between.name(meta[2]) == "rec2"

    # run a compaction and, concurrently, attempt the second rename.  The
    # writer lock serializes them but both must complete without error.
    compact_done = threading.Event()

    def do_compact():
        project.compact()
        compact_done.set()

    comp_thread = threading.Thread(target=do_compact)
    comp_thread.start()
    time.sleep(0.05)
    # rename while compaction is (or is about to be) running
    project.rename(meta[2], "name-B")
    comp_thread.join()
    assert compact_done.is_set()

    after = project.open_session()
    assert after.name(meta[0]) == "name-A"
    assert after.name(meta[2]) == "name-B"

    # old sessions keep their opened-time names
    assert before.name(meta[0]) == "rec0"
    assert before.name(meta[2]) == "rec2"
    assert between.name(meta[0]) == "name-A"
    assert between.name(meta[2]) == "rec2"

    # a second compaction with every session still open
    project.compact()
    time.sleep(0.2)
    stop.set()
    for t in readers:
        t.join()
    assert not errors, errors[:3]

    # fresh review session sees both corrections and exact bytes
    fresh = project.open_session()
    assert fresh.name(meta[0]) == "name-A"
    assert fresh.name(meta[2]) == "name-B"
    for mid, idx in ((meta[0], 0), (meta[2], 2)):
        assert fresh.read_all_essence(mid) == expected_bytes(
            0, idx, 0, SIZES[idx], SIZES[idx]
        )

    with aaf2.open(PATH, "rb") as f:
        names = sorted(m.name for m in f.content.mobs)
        assert names == ["name-A", "name-B"]
    assert os.path.isfile(PATH) and not os.path.islink(PATH)

    project.close()
    print("ALL CONCURRENT RENAME/COMPACT TESTS PASSED")


if __name__ == "__main__":
    main()
