"""Integrity checks: MobIDs, properties, references, rb tree, exact bytes."""
import hashlib
import os
import shutil
import sys

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/src")

import aaf2
from aaf2.cfb import CompoundFileBinary
from compact import open_project
from compact_tests.build_helpers import (
    build_three_recordings,
    expected_bytes,
    delete_middle_recording,
)

SANDBOX = "/workspace/sandbox_t2"
SIZES = [1 * 1024 * 1024, 2 * 1024 * 1024, 1 * 1024 * 1024]


def essence_hashes(path):
    out = {}
    with aaf2.open(path, "rb") as f:
        for ed in f.content.essencedata:
            out[bytes(ed.mob_id.bytes_le)] = hashlib.md5(
                ed.open("r").read()
            ).hexdigest()
    return out


def main():
    shutil.rmtree(SANDBOX, ignore_errors=True)
    os.makedirs(SANDBOX)
    path = os.path.join(SANDBOX, "integ.aaf")
    meta = build_three_recordings(path, SIZES)
    delete_middle_recording(path)

    before_mob_ids = None
    before_hashes = essence_hashes(path)
    with aaf2.open(path, "rb") as f:
        before_mob_ids = sorted(
            (bytes(m.mob_id.bytes_le), m.name) for m in f.content.mobs
        )
        # capture full property blobs of surviving mobs
        before_props = {}
        for m in f.content.mobs:
            pe = m.dir.get("properties")
            before_props[bytes(m.mob_id.bytes_le)] = f.cfb.open(pe, "r").read()

    project = open_project(path)
    s0 = project.open_session()
    project.rename(meta[0], "renamed-zero")
    project.compact()
    project.rename(meta[2], "renamed-two")
    project.compact()
    project.close()

    # 1. regular file, pyaaf2 opens it
    assert os.path.isfile(path) and not os.path.islink(path)
    with open(path, "rb") as fh:
        cfb = CompoundFileBinary(fh, "rb")
        cfb.validate_directory_structure()
        # no FREESECT hole in the middle of live chains
        free = [i for i, v in enumerate(cfb.fat) if v == 0xFFFFFFFF]
        if free:
            assert free == list(range(min(free), len(cfb.fat))), \
                "free sectors must only be a trailing tail"
    print("rb tree + trailing-only free sectors OK")

    # 2. MobIDs preserved
    with aaf2.open(path, "rb") as f:
        after_ids = sorted(
            (bytes(m.mob_id.bytes_le), m.name) for m in f.content.mobs
        )
    after_id_set = {x[0] for x in after_ids}
    before_id_set = {x[0] for x in before_mob_ids}
    assert after_id_set == before_id_set, "MobID set changed"
    assert meta[1] not in after_id_set, "deleted mob reappeared"
    names = dict(after_ids)
    assert names[meta[0]] == "renamed-zero"
    assert names[meta[2]] == "renamed-two"
    print("MobIDs preserved, names correct, deleted mob gone OK")

    # 3. property blobs preserved apart from the Name property text, and all
    #    strong references still resolve.
    def strip_name(blob):
        from compact.cfb_compact import _parse_properties, _build_properties
        version, headers, data = _parse_properties(blob)
        kept = [(h, d) for h, d in zip(headers, data) if h[0] != 0x4402]
        if not kept:
            return b""
        h2 = [list(h) for h, _ in kept]
        d2 = [d for _, d in kept]
        return _build_properties(version, h2, d2)

    with aaf2.open(path, "rb") as f:
        for m in f.content.mobs:
            key = bytes(m.mob_id.bytes_le)
            pe = m.dir.get("properties")
            after_blob = f.cfb.open(pe, "r").read()
            before_blob = before_props[key]
            assert strip_name(after_blob) == strip_name(before_blob), \
                "non-Name properties changed"
        # references resolve: every surviving mob keeps its descriptor
        for m in f.content.mobs:
            assert m.descriptor is not None
    print("non-Name properties + references preserved OK")

    # 4. embedded essence bytes byte-identical
    after_hashes = essence_hashes(path)
    assert after_hashes == before_hashes, "essence bytes changed"
    print("embedded essence byte-identical OK")

    # 5. session reads exact bytes from arbitrary positions
    project = open_project(path)
    s = project.open_session()
    for mob_id, idx in ((meta[0], 0), (meta[2], 2)):
        for off in (0, 12345, SIZES[idx] - 777):
            got = s.read_essence(mob_id, off, 777)
            want = expected_bytes(0, idx, off, 777, SIZES[idx])
            assert got == want
    project.close()
    print("arbitrary-position session reads OK")

    print("ALL INTEGRITY TESTS PASSED")


if __name__ == "__main__":
    main()
