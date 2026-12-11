"""
Crash recovery tests.

A worker process is hard-killed (os._exit, no cleanup) at chosen points of a
compaction.  Reopening the project must either finish the compaction or leave
a readable, re-compactable file, while every previously confirmed rename
survives and essence bytes stay exact.
"""
import os
import shutil
import subprocess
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

SANDBOX = "/workspace/sandbox_crash"
SIZES = [1024 * 1024, 2 * 1024 * 1024, 1024 * 1024]
WORKER = "/workspace/compact_tests/crash_worker.py"


def run_worker(path, point, index=20):
    env = dict(os.environ)
    env["CRASH_PATH"] = path
    env["CRASH_POINT"] = point
    env["CRASH_INDEX"] = str(index)
    return subprocess.run(
        [sys.executable, "-I", WORKER],
        env=env, capture_output=True, text=True,
    )


def reopen_and_check(path, meta, expect_name, compacted):
    # opening must recover or leave a readable image
    project = open_project(path)
    session = project.open_session()
    # confirmed rename visible in a fresh session
    assert session.name(meta[0]) == expect_name
    for mob_id, idx in ((meta[0], 0), (meta[2], 2)):
        got = session.read_essence(mob_id, 4321, 9001)
        want = expected_bytes(0, idx, 4321, 9001, SIZES[idx])
        assert got == want, "essence bytes wrong after recovery"

    # normal pyaaf2 entry point still opens it
    with aaf2.open(path, "rb") as f:
        names = {bytes(m.mob_id.bytes_le): m.name for m in f.content.mobs}
        assert names[meta[0]] == expect_name
        assert meta[1] not in names

    if not compacted:
        # a not-yet-committed compaction may be rolled back: file must stay
        # compactable again and still correct afterwards
        project.compact()
        with aaf2.open(path, "rb") as f:
            names = {bytes(m.mob_id.bytes_le): m.name for m in f.content.mobs}
            assert names[meta[0]] == expect_name
    project.close()


def setup(path):
    shutil.rmtree(os.path.dirname(path), ignore_errors=True)
    os.makedirs(os.path.dirname(path))
    meta = build_three_recordings(path, SIZES)
    delete_middle_recording(path)
    # confirm a rename before compaction; it must survive every crash
    project = open_project(path)
    project.rename(meta[0], "confirmed-name")
    project.close()
    return meta


def main():
    # case A: killed mid write (before commit marker)
    path_a = os.path.join(SANDBOX, "a", "proj.aaf")
    meta_a = setup(path_a)
    res = run_worker(path_a, "sector", index=30)
    assert res.returncode == 137, res.stderr
    print("case A killed mid-write")
    reopen_and_check(path_a, meta_a, "confirmed-name", compacted=False)
    print("case A recovery OK")

    # case B: killed right after the durable commit marker, before install
    path_b = os.path.join(SANDBOX, "b", "proj.aaf")
    meta_b = setup(path_b)
    res = run_worker(path_b, "after_commit_marker")
    assert res.returncode == 137, res.stderr
    print("case B killed after commit marker")
    base_before = disk_usage([path_b])
    reopen_and_check(path_b, meta_b, "confirmed-name", compacted=True)
    print("case B recovery (compaction finalized) OK")

    # case C: killed after image install, before journal reset
    path_c = os.path.join(SANDBOX, "c", "proj.aaf")
    meta_c = setup(path_c)
    res = run_worker(path_c, "after_install")
    assert res.returncode == 137, res.stderr
    print("case C killed after install")
    reopen_and_check(path_c, meta_c, "confirmed-name", compacted=True)
    print("case C recovery OK")

    # case D: repeated crashes during one logical compaction
    path_d = os.path.join(SANDBOX, "d", "proj.aaf")
    meta_d = setup(path_d)
    for idx in (10, 40, 80):
        res = run_worker(path_d, "sector", index=idx)
        assert res.returncode == 137
    reopen_and_check(path_d, meta_d, "confirmed-name", compacted=False)
    print("case D repeated mid-write crashes OK")

    print("ALL CRASH RECOVERY TESTS PASSED")


if __name__ == "__main__":
    main()
