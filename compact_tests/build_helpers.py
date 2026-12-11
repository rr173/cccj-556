"""Helpers to build representative pyaaf2 AAF projects for the tests."""
import os
import sys

sys.path.insert(0, "/workspace/src")
sys.path.insert(0, "/workspace")

import aaf2


def make_pcm_descriptor(f, sample_count):
    d = f.create.PCMDescriptor()
    d["Channels"].value = 1
    d["BlockAlign"].value = 2
    d["SampleRate"].value = 48000
    d["AverageBPS"].value = 96000
    d["QuantizationBits"].value = 16
    d["AudioSamplingRate"].value = 48000
    d.length = sample_count
    return d


def _pattern_block(index):
    """
    Deterministic 256-byte permutation unique per recording.  Built once with
    a tiny LCG; essence content is this block repeated with a per-recording
    phase, so multi-hundred-MiB files generate at C speed and any byte range
    is reproducible in O(length) without storing the source data.
    """
    perm = list(range(256))
    state = (index * 2654435761 + 1) & 0xFFFFFFFF
    # Fisher-Yates with the LCG as the random source
    for i in range(255, 0, -1):
        state = (1103515245 * state + 12345) & 0x7FFFFFFF
        j = state % (i + 1)
        perm[i], perm[j] = perm[j], perm[i]
    return bytes(perm)


_PATTERN_BLOCKS = {i: _pattern_block(i) for i in range(8)}


def expected_bytes(seed, index, offset, length, total_size=None):
    """
    Recompute the exact essence bytes for recording ``index`` at
    [offset, offset+length).  The stream is block[index] repeated forever
    with a per-recording phase.
    """
    block = _PATTERN_BLOCKS[index]
    phase = (index * 31) & 0xFF
    start = (offset + phase) & 0xFF
    rotated = block[start:] + block[:start]
    full, rem = divmod(length, 256)
    return rotated * full + rotated[:rem]


def build_three_recordings(path, sizes, seed=0):
    """
    Write three embedded PCM recordings with the given byte sizes using
    deterministic, reproducible content.
    Returns {rec_index: mob_id_bytes}.
    """
    meta = {}
    chunk_size = 1024 * 1024
    with aaf2.open(path, "w") as f:
        for i, size in enumerate(sizes):
            mob = f.create.SourceMob("rec%d" % i)
            f.content.mobs.append(mob)
            ed = f.create.EssenceData()
            ed.mob = mob
            f.content.essencedata.append(ed)
            stream = ed.open("w")
            remaining = size
            position = 0
            while remaining:
                n = min(chunk_size, remaining)
                stream.write(expected_bytes(seed, i, position, n, size))
                position += n
                remaining -= n
            mob.descriptor = make_pcm_descriptor(f, size // 2)
            meta[i] = bytes(mob.mob_id.bytes_le)
    return meta


def delete_middle_recording(path):
    """Delete rec1 (the middle recording) and its essence, like the brief."""
    with aaf2.open(path, "rw") as f:
        target = None
        for mob in f.content.mobs:
            if mob.name == "rec1":
                target = mob
                break
        if target is None:
            return
        ed = f.content.essencedata.get(target.mob_id)
        ed_dir = ed.dir if ed is not None else None
        f.content.mobs.pop(target.mob_id)
        if ed is not None:
            f.content.essencedata.pop(ed.mob_id)
            if ed_dir is not None:
                f.cfb.rmtree(ed_dir)


def disk_usage(paths):
    """Total 512-byte blocks allocated across the given files/dirs."""
    total = 0
    for p in paths:
        if not os.path.exists(p):
            continue
        st = os.lstat(p)
        total += st.st_blocks * 512
        if os.path.isdir(p):
            for name in os.listdir(p):
                total += disk_usage(os.path.join(p, name))
    return total
