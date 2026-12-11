"""Small scale correctness tests for the compaction API."""
import os
import sys

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/src")

import aaf2
from compact import open_project
from compact_tests.build_helpers import (
    build_three_recordings,
    expected_bytes,
    delete_middle_recording,
    disk_usage,
)

SANDBOX = "/workspace/sandbox_t"
PATH = os.path.join(SANDBOX, "small.aaf")
SIZES = [2 * 1024 * 1024, 3 * 1024 * 1024, 2 * 1024 * 1024]


def main():
    if os.path.exists(SANDBOX):
        import shutil
        shutil.rmtree(SANDBOX)
    os.makedirs(SANDBOX)

    meta = build_three_recordings(PATH, SIZES)
    delete_middle_recording(PATH)

    baseline = disk_usage([PATH])
    print("baseline du", baseline)

    project = open_project(PATH)

    # snapshot session opened before any rename/compact
    session0 = project.open_session()
    ids = set(session0.mob_ids())
    assert ids == {meta[0], meta[2]}, "deleted mob must not reappear"
    assert session0.name(meta[0]) == "rec0"
    assert session0.name(meta[2]) == "rec2"

    # read from arbitrary sample positions and verify exact bytes
    checks = [
        (meta[0], 12345, 77777),
        (meta[2], SIZES[2] - 9999, 9999),
        (meta[0], 0, SIZES[0]),  # full read
    ]
    for mob_id, offset, length in checks:
        idx = 0 if mob_id == meta[0] else 2
        got = session0.read_essence(mob_id, offset, length)
        want = expected_bytes(0, idx, offset, length, SIZES[idx])
        assert got == want, "essence bytes mismatch"
    print("pre-compact reads OK")

    # first rename while session0 is open
    project.rename(meta[0], "rec0_v1")
    session1 = project.open_session()
    assert session1.name(meta[0]) == "rec0_v1"
    assert session0.name(meta[0]) == "rec0", "old session keeps old name"
    # old session still reads exact bytes
    got = session0.read_essence(meta[2], 4096, 4096)
    want = expected_bytes(0, 2, 4096, 4096, SIZES[2])
    assert got == want
    print("rename 1 + snapshot names OK")

    # compact while sessions stay open and reads continue
    project.compact()
    assert os.path.isfile(PATH) and not os.path.islink(PATH), \
        "path must remain a regular file"

    # reopen through the normal pyaaf2 entry point
    with aaf2.open(PATH, "rb") as f:
        names = sorted(mob.name for mob in f.content.mobs)
        assert "rec1" not in names
        assert "rec0_v1" in names
        assert "rec2" in names
        surviving_ids = sorted(
            bytes(mob.mob_id.bytes_le) for mob in f.content.mobs
        )
        assert surviving_ids == sorted([meta[0], meta[2]])
        # essence readable and exact
        ed0 = f.content.essencedata.get(
            aaf2.mobid.MobID(bytes_le=meta[0])
        )
        data = ed0.open("r").read()
        assert data == expected_bytes(0, 0, 0, SIZES[0], SIZES[0])
    print("pyaaf2 reopen after compact OK")

    # pre-compact sessions still read exact bytes from arbitrary positions
    for mob_id, offset, length in checks:
        idx = 0 if mob_id == meta[0] else 2
        got = session0.read_essence(mob_id, offset, length)
        want = expected_bytes(0, idx, offset, length, SIZES[idx])
        assert got == want, "post-compact old-session bytes mismatch"
    assert session0.name(meta[0]) == "rec0"
    assert session1.name(meta[0]) == "rec0_v1"
    print("old session reads across compact OK")

    # second rename, with sessions from before compact still open
    project.rename(meta[2], "rec2_v2")
    session2 = project.open_session()
    assert session2.name(meta[2]) == "rec2_v2"
    assert session0.name(meta[2]) == "rec2"
    assert session1.name(meta[2]) == "rec2"

    # second compact, all sessions retained
    project.compact()
    with aaf2.open(PATH, "rb") as f:
        names = sorted(mob.name for mob in f.content.mobs)
        assert names == ["rec0_v1", "rec2_v2"]
    for s in (session0, session1, session2):
        got = s.read_essence(meta[0], 555, 3333)
        assert got == expected_bytes(0, 0, 555, 3333, SIZES[0])
    print("second rename + second compact OK")

    project.close()
    print("ALL SMALL TESTS PASSED")


if __name__ == "__main__":
    main()
