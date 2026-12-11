"""
End-to-end usage example for the AAF compaction API.

Run with:  python3 -I demo.py
"""
import os
import shutil
import sys

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/src")

from compact import open_project
from compact_tests.build_helpers import (
    build_three_recordings,
    expected_bytes,
    delete_middle_recording,
)
from compact_tests.disk_monitor import allocated

MIB = 1024 * 1024
SANDBOX = "/workspace/sandbox_demo"
PATH = os.path.join(SANDBOX, "demo.aaf")


def main():
    shutil.rmtree(SANDBOX, ignore_errors=True)
    os.makedirs(SANDBOX)

    # representative project: 192 / 256 / 192 MiB embedded PCM recordings
    sizes = [192 * MIB, 256 * MIB, 192 * MIB]
    meta = build_three_recordings(PATH, sizes)
    delete_middle_recording(PATH)            # pyaaf2 leaves a middle hole
    print("allocated before: %.1f MiB" % (allocated(PATH) / MIB))

    project = open_project(PATH)

    # review session: snapshot opened before any correction/compaction
    review = project.open_session()

    # editor confirms a name correction while the review session is open
    project.rename(meta[0], "Take_01_corrected")

    # compact returns the deleted recording's disk space; the review session
    # keeps reading the exact bytes and the name it opened with
    project.compact()

    # a second correction and compaction, original session still open
    project.rename(meta[2], "Take_03_corrected")
    project.compact()

    print("allocated after:  %.1f MiB" % (allocated(PATH) / MIB))

    # the old session is unaffected and still byte-exact
    assert review.name(meta[0]) == "rec0"
    sample = review.read_essence(meta[2], 1234567, 4096)
    assert sample == expected_bytes(0, 2, 1234567, 4096, sizes[2])

    # a newly opened review session sees the confirmed names
    fresh = project.open_session()
    assert fresh.name(meta[0]) == "Take_01_corrected"
    assert fresh.name(meta[2]) == "Take_03_corrected"

    # the path is still a regular file pyaaf2 opens directly
    assert os.path.isfile(PATH) and not os.path.islink(PATH)
    project.close()
    print("DEMO OK")


if __name__ == "__main__":
    main()
