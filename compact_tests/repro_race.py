"""Focused race repro: multiple compactions + concurrent readers, diagnostics."""
import os, shutil, sys, threading
sys.path.insert(0, "/workspace"); sys.path.insert(0, "/workspace/src")
from compact import open_project
from compact_tests.build_helpers import build_three_recordings, expected_bytes, delete_middle_recording

MIB = 1024*1024
SIZES = [32*MIB, 24*MIB, 32*MIB]
SANDBOX = "/workspace/sandbox_race"
PATH = os.path.join(SANDBOX, "r.aaf")

def main():
    shutil.rmtree(SANDBOX, ignore_errors=True); os.makedirs(SANDBOX)
    meta = build_three_recordings(PATH, SIZES)
    delete_middle_recording(PATH)
    proj = open_project(PATH)
    s0 = proj.open_session()
    stop = threading.Event()
    errors = []
    def reader(mid, idx):
        st = 7
        while not stop.is_set():
            st = (1103515245*st+12345)&0x7FFFFFFF
            off = st % (SIZES[idx]-4096)
            n = 1+(st%4096)
            try:
                got = s0.read_essence(mid, off, n)
            except Exception as exc:
                import traceback
                errors.append(("EXC", repr(exc)))
                traceback.print_exc()
                return
            want = expected_bytes(0, idx, off, n, SIZES[idx])
            if got != want:
                info = s0._by_id[mid]
                gsid = info.fat_chain[off//4096]
                with proj.io_lock:
                    kind, tgt, rsid = proj.resolve_for_read(s0.gen_id, gsid)
                    from compact.aaf_project import _pread
                    sec = _pread(tgt, 4096, (rsid+1)*4096)
                errors.append((idx, off, gsid, kind, rsid, sec[:8].hex(),
                               want[:8].hex(), proj.compaction is not None))
                return
    ts = [threading.Thread(target=reader, args=(meta[0],0)),
          threading.Thread(target=reader, args=(meta[2],2))]
    for t in ts: t.start()
    for r in range(4):
        proj.compact()
        print("compact", r, "done; errors so far", errors[:1])
        if errors: break
    stop.set()
    for t in ts: t.join()
    if errors:
        print("FAIL", errors[:3])
        idx, off, gsid, kind, rsid, gh, wh, inflight = errors[0]
        mig = proj.migrations[0]
        print("failing gen0 sid", gsid)
        print("  in migration.punched_sids?", gsid in mig.punched_sids)
        print("  in source_to_new?", gsid in mig.source_to_new)
        # which essence chain owns it, and is it a data (copy) sector?
        for mid, m in s0._by_id.items():
            if gsid in m.fat_chain:
                print("  owner essence chain idx", m.fat_chain.index(gsid),
                      "is_mini", m.is_mini)
        print("  migration punched total", len(mig.punched_sids),
              "map total", len(mig.source_to_new))
    else:
        print("RACE REPRO PASSED")
    proj.close()

if __name__ == "__main__":
    main()
