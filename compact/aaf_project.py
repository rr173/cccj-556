"""
Crash safe, multi session compaction API for a local pyaaf2 AAF project.

Public surface:

* :func:`open_project` opens an AAF path and makes it compactable,
* :meth:`Project.rename` commits a crash safe Mob name correction,
* :meth:`Project.compact` returns deleted-object disk space to the file
  system while read sessions stay usable,
* :meth:`Project.open_session` returns a snapshot view: the session keeps
  the names and byte layout it opened with for its whole life, even across
  compactions and later renames.

Concurrency model
-----------------
At most one writer (rename or compact) at a time, coordinated with an flock
on a lock file.  Read sessions never block.  Every new image is built as a
separate shadow file; no byte of a file a session has open is ever
overwritten.  Switching the user visible path to a freshly built image is a
single atomic ``rename``.  Old inodes stay alive precisely as long as some
session holds them open.

Cross-generation reads
----------------------
Each compaction remaps every live sector.  A session opened against an older
generation resolves its sectors by following a chain of ``Migration``
objects (one per compaction) until it reaches a sector that is still backed
by real blocks.  This lets a session keep reading the exact bytes it opened
with even after its own inode has had those blocks punched out.

Disk peak
---------
Deleted FREESECT sectors are punched out of the old inode first, then each
4 MiB of flushed shadow data is balanced by punching the just-copied source
sectors, so the extra transient allocation stays a few MiB regardless of
project size.  Linux ``fallocate(PUNCH_HOLE)`` keeps file size while
releasing blocks; reads of punched regions return zeros, but those sectors
belong to no surviving object.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import fcntl
import io
import os
import struct
import tempfile
import threading

import aaf2

from .aaf_meta import RawImage
from .cfb_compact import CompactPlan, CompactPlanError, SECTOR_SIZE
from aaf2.cfb import CompoundFileBinary

# ---------------------------------------------------------------------------
# fallocate
# ---------------------------------------------------------------------------

_libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
_FALLOC_FL_PUNCH_HOLE = 0x02
_FALLOC_FL_KEEP_SIZE = 0x01


def punch_hole(fd, offset, length):
    rc = _libc.fallocate(
        fd,
        _FALLOC_FL_PUNCH_HOLE | _FALLOC_FL_KEEP_SIZE,
        ctypes.c_longlong(offset),
        ctypes.c_longlong(length),
    )
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, "fallocate(PUNCH_HOLE): %s" % os.strerror(err))


def _merge_sid_ranges(sids):
    """Merge an iterable of sector ids into inclusive (start, end) ranges."""
    ordered = sorted(sids)
    ranges = []
    for sid in ordered:
        if ranges and sid == ranges[-1][1] + 1:
            ranges[-1][1] = sid
        else:
            ranges.append([sid, sid])
    return ranges


def punch_ranges(fd, sids):
    """Punch every sector in ``sids`` with one call per contiguous range."""
    for start, end in _merge_sid_ranges(sids):
        offset = (start + 1) * SECTOR_SIZE
        length = (end - start + 1) * SECTOR_SIZE
        punch_hole(fd, offset, length)


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_all(fd, data):
    mv = memoryview(data)
    while mv:
        n = os.write(fd, mv)
        mv = mv[n:]


def _pread(fd, size, offset):
    out = bytearray()
    remaining = size
    while remaining:
        chunk = os.pread(fd, remaining, offset)
        if not chunk:
            chunk = b"\x00" * remaining
        out += chunk
        offset += len(chunk)
        remaining -= len(chunk)
    return bytes(out)


# ---------------------------------------------------------------------------
# journal
# ---------------------------------------------------------------------------

JOURNAL_MAGIC = b"PYAAF2COMPJNL001"
STATE_READY = 0
STATE_COMPACTING = 1
STATE_COMMITTED = 2

_J_HEADER = struct.Struct("<16sHHII")
_J_REC_HDR = struct.Struct("<H")


class Journal(object):
    def __init__(self, path):
        self.path = path
        self.state = STATE_READY
        self.generation = 0
        self.progress = 0
        self.renames = {}          # mob_id (32 bytes) -> name

    def load(self):
        with open(self.path, "rb") as f:
            blob = f.read()
        if blob[:16] != JOURNAL_MAGIC:
            raise CompactPlanError("bad journal magic")
        _magic, version, state, gen, count = _J_HEADER.unpack_from(blob, 0)
        if version != 1:
            raise CompactPlanError("unsupported journal version %d" % version)
        pos = _J_HEADER.size
        renames = {}
        for _ in range(count):
            (name_len,) = _J_REC_HDR.unpack_from(blob, pos)
            pos += _J_REC_HDR.size
            name = blob[pos:pos + name_len].decode("utf-8")
            pos += name_len
            mob_id = blob[pos:pos + 32]
            pos += 32
            renames[mob_id] = name
        self.state = state
        self.generation = gen
        self.renames = renames
        return self

    def save(self, fsync=True):
        payload = bytearray()
        payload += _J_HEADER.pack(
            JOURNAL_MAGIC, 1, self.state, self.generation, len(self.renames)
        )
        for mob_id, name in self.renames.items():
            nb = name.encode("utf-8")
            payload += _J_REC_HDR.pack(len(nb))
            payload += nb
            payload += mob_id
        directory = os.path.dirname(self.path)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".journal.")
        try:
            _write_all(fd, payload)
            if fsync:
                os.fsync(fd)
            os.close(fd)
            os.rename(tmp, self.path)
            if fsync:
                _fsync_dir(directory)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise


# ---------------------------------------------------------------------------
# generations and migrations
# ---------------------------------------------------------------------------

class Generation(object):
    """One immutable CFB image, kept alive by an open fd and session refs."""

    def __init__(self, gen_id, fd, raw):
        self.gen_id = gen_id
        self.fd = fd
        self.raw = raw                 # RawImage over fd
        self.refs = 0


class Migration(object):
    """Sector remap from one generation's image to the next one's."""

    def __init__(self, source_gen, target_gen, source_to_new, punched_sids):
        self.source_gen = source_gen
        self.target_gen = target_gen
        self.source_to_new = source_to_new
        self.punched_sids = punched_sids


# ---------------------------------------------------------------------------
# project
# ---------------------------------------------------------------------------

class Project(object):
    def __init__(self, path):
        self.user_path = os.path.abspath(path)
        self.directory = self.user_path + ".compactor"
        self.shadow_path = os.path.join(self.directory, "shadow.aaf")
        self.journal_path = os.path.join(self.directory, "journal")
        self.lock_path = os.path.join(self.directory, "lock")

        os.makedirs(self.directory, exist_ok=True)
        _fsync_dir(os.path.dirname(self.directory))

        self._lock_fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        # in-process coordination between the compaction puncher and read
        # sessions, so a sector can never be punched between a reader's
        # punched-check and its pread.
        self.io_lock = threading.RLock()
        # process-local serialization of writers (flock alone does not block
        # sibling threads sharing the lock file descriptor).
        self._writer_thread_lock = threading.RLock()
        self.generations = {}
        self.migrations = []                 # ordered source_gen -> target
        self.sessions = []
        self.compaction = None

        # opening may run recovery; serialize it with any in-flight writer.
        fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
        try:
            self.journal = self._open_or_init_journal()
            self.active_generation = self.journal.generation
            self._recover()
            self._open_generation(self.active_generation)
        finally:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)

    # -- journal / recovery ------------------------------------------------

    def _open_or_init_journal(self):
        if os.path.exists(self.journal_path):
            return Journal(self.journal_path).load()
        journal = Journal(self.journal_path)
        journal.state = STATE_READY
        journal.generation = 0
        journal.save()
        return journal

    def _recover(self):
        journal = self.journal
        if journal.state == STATE_READY:
            if os.path.exists(self.shadow_path):
                os.unlink(self.shadow_path)
            self._ensure_renames_baked()
            return
        if journal.state == STATE_COMMITTED:
            tmp_path = self.user_path + ".install.tmp"
            # The image is fully built.  Depending on where the kill landed
            # it is still shadow.aaf, mid-rename at install.tmp, or already
            # installed at the user path.  Finish whichever step remains.
            if os.path.exists(self.shadow_path) or os.path.exists(tmp_path):
                self._install_shadow()
            elif not os.path.exists(self.user_path):
                raise CompactPlanError(
                    "committed compaction missing its image"
                )
            # else: the install completed but the journal reset did not run.
            journal.state = STATE_READY
            journal.progress = 0
            journal.generation += 1
            journal.save()
            return
        if journal.state == STATE_COMPACTING:
            self._resume_compaction()
            return
        raise CompactPlanError("unknown journal state %d" % journal.state)

    def _open_generation(self, gen_id):
        if gen_id in self.generations:
            return self.generations[gen_id]
        fd = os.open(self.user_path, os.O_RDONLY)
        raw = RawImage(fd)
        gen = Generation(gen_id, fd, raw)
        self.generations[gen_id] = gen
        return gen

    # -- locking -----------------------------------------------------------

    class _Lock(object):
        """
        Writer mutual exclusion.  A process-local RLock serializes threads
        (an flock on one fd does not block sibling threads in the same
        process), while the flock serializes against other processes that
        open the same project.
        """

        def __init__(self, project):
            self.project = project

        def __enter__(self):
            self.project._writer_thread_lock.acquire()
            fcntl.flock(self.project._lock_fd, fcntl.LOCK_EX)
            return self.project

        def __exit__(self, *exc):
            fcntl.flock(self.project._lock_fd, fcntl.LOCK_UN)
            self.project._writer_thread_lock.release()

    def writer_lock(self):
        return Project._Lock(self)

    # -- name correction ---------------------------------------------------

    def rename(self, mob_id, new_name):
        key = _mob_key(mob_id)
        # writer_lock makes rename and compact strictly serial within this
        # process (and across processes via the flock).  A review session can
        # therefore stay open while the correction is confirmed.
        with self.writer_lock():
            # a crash recovery may still be finishing; roll it forward first.
            if self.journal.state != STATE_READY:
                self._recover()
            # durable intent first, so a crash at any later point keeps the
            # confirmed correction and it is reapplied on recovery.
            self.journal.renames[key] = new_name
            self.journal.state = STATE_READY
            self.journal.save()
            self._bake_rename(key, new_name)

    def _bake_rename(self, mob_key, new_name):
        with aaf2.open(self.user_path, "r+") as f:
            mob = f.content.mobs.get(aaf2.mobid.MobID(bytes_le=mob_key))
            if mob is None:
                raise CompactPlanError("no mob with given id")
            if mob.name != new_name:
                mob.name = new_name

    def _ensure_renames_baked(self):
        if not self.journal.renames:
            return
        with aaf2.open(self.user_path, "r+") as f:
            changed = False
            for mob_key, new_name in self.journal.renames.items():
                mob = f.content.mobs.get(aaf2.mobid.MobID(bytes_le=mob_key))
                if mob is not None and mob.name != new_name:
                    mob.name = new_name
                    changed = True
            if changed:
                f.save()

    # -- compaction --------------------------------------------------------

    def compact(self, crash_hook=None):
        with self.writer_lock():
            self._run_compaction(crash_hook=crash_hook, resume_progress=0)

    def _resume_compaction(self):
        self._run_compaction(
            crash_hook=None, resume_progress=self.journal.progress
        )

    def _run_compaction(self, crash_hook, resume_progress):
        journal = self.journal
        source_gen_id = journal.generation
        source_gen = self._open_generation(source_gen_id)

        journal.state = STATE_COMPACTING
        journal.progress = resume_progress
        journal.save()

        # opened read/write: fallocate(PUNCH_HOLE) requires a writable fd,
        # even though no byte content is ever overwritten.
        src_fd = os.open(self.user_path, os.O_RDWR)
        # CompoundFileBinary owns this python file object and closes it; give
        # it a duplicated descriptor so src_fd stays usable for punching.
        cfb_fd = os.dup(src_fd)
        src_file = io.open(cfb_fd, "rb", closefd=True)
        cfb = CompoundFileBinary(src_file, "rb")
        name_overrides = self._name_overrides(cfb)
        plan = CompactPlan(cfb, name_overrides=name_overrides)

        shadow_exists = (
            resume_progress > 0 and os.path.exists(self.shadow_path)
        )
        if shadow_exists:
            # resume: durable sectors below progress already live here, so
            # keep them and continue writing from the high-water mark.
            shadow_fd = os.open(self.shadow_path, os.O_RDWR, 0o644)
        else:
            shadow_fd = os.open(
                self.shadow_path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644
            )
        driver = _LiveCompaction(
            self, cfb, src_fd, src_file, shadow_fd, plan,
            resume_progress, crash_hook
        )
        # Build the routing table before any punch can be observed by a
        # reader, and keep ``compaction`` published until the committed
        # migration replaces it.  There must be no window where the source
        # blocks are released but neither routing table knows the sid.
        source_to_new = {src: new for new, src in plan.copy_map.items()}
        self.compaction = driver
        try:
            driver.run()

            journal.state = STATE_COMMITTED
            journal.progress = 0
            journal.save()
            if crash_hook is not None:
                crash_hook("after_commit_marker", 0)

            target_gen_id = source_gen_id + 1
            self._install_shadow()
            if crash_hook is not None:
                crash_hook("after_install", 0)
            target_gen = self._open_generation(target_gen_id)

            routable_punched = frozenset(
                sid for sid in driver.punched_sids if sid in source_to_new
            )
            # Publish the migration while still holding the io lock and while
            # the live driver routing table is present, then retire the
            # driver atomically with respect to readers.
            with self.io_lock:
                self.migrations.append(Migration(
                    source_gen=source_gen_id,
                    target_gen=target_gen_id,
                    source_to_new=source_to_new,
                    punched_sids=routable_punched,
                ))
                self.compaction = None

            journal.state = STATE_READY
            journal.generation = target_gen_id
            journal.save()
            self.active_generation = target_gen_id
        finally:
            # only clear on an unexpected error path; normal path clears above
            if self.compaction is driver:
                self.compaction = None

        # the source image can be dropped once no session pins it
        if source_gen.refs == 0 and source_gen_id != target_gen_id:
            source_gen.raw.close()
            os.close(source_gen.fd)
            del self.generations[source_gen_id]

    def _name_overrides(self, cfb):
        if not self.journal.renames:
            return {}
        overrides = {}
        raw = self.generations[self.journal.generation].raw
        for mob in raw.mobs:
            if mob.mob_id in self.journal.renames:
                entry = cfb.find(mob.storage_path)
                if entry is not None:
                    overrides[entry.path()] = \
                        self.journal.renames[mob.mob_id]
        return overrides

    def _install_shadow(self):
        tmp_path = self.user_path + ".install.tmp"
        # tolerate a crash in the middle of the two-step rename: the fully
        # built image is either still shadow.aaf or already at install.tmp.
        if os.path.exists(self.shadow_path):
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            os.rename(self.shadow_path, tmp_path)
            _fsync_dir(self.directory)
        elif not os.path.exists(tmp_path):
            raise CompactPlanError(
                "compaction committed but neither shadow nor install "
                "temp image is present"
            )
        fd = os.open(tmp_path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp_path, self.user_path)
        _fsync_dir(os.path.dirname(self.user_path))

    # -- cross generation sector resolution -------------------------------

    def resolve_sector(self, gen_id, sid):
        """
        Return (fd, fat_sid) holding the 4 KiB sector identified by ``sid``
        in generation ``gen_id``, following the migration chain as needed.
        """
        current_gen = gen_id
        current_sid = sid
        # fixed point over the ordered migration chain
        while True:
            hop = None
            for migration in self.migrations:
                if migration.source_gen != current_gen:
                    continue
                if current_sid not in migration.punched_sids:
                    continue
                new_sid = migration.source_to_new.get(current_sid)
                if new_sid is not None:
                    hop = (migration.target_gen, new_sid)
                break
            if hop is None:
                break
            current_gen, current_sid = hop
        gen = self.generations[current_gen]
        return gen.fd, current_sid

    def resolve_for_read(self, gen_id, sid):
        """
        Resolve a sector for a read session, accounting for both committed
        migrations and a compaction currently punching its source image.
        Must be called while holding io_lock.
        """
        current_gen, current_sid = gen_id, sid

        # 1. walk committed migration hops.  Migrations form an ordered chain
        #    gen0->gen1->gen2..., so repeat passes until no further hop
        #    applies (a single pass cannot cross more than one generation).
        while True:
            hop = None
            for migration in self.migrations:
                if migration.source_gen != current_gen:
                    continue
                if current_sid not in migration.punched_sids:
                    continue
                new_sid = migration.source_to_new.get(current_sid)
                if new_sid is not None:
                    hop = (migration.target_gen, new_sid)
                break
            if hop is None:
                break
            current_gen, current_sid = hop

        # 2. an in-flight compaction may already have punched the generation
        #    we landed on; route to its durable shadow in that case.  Data
        #    sectors are only marked punched after their shadow copy was
        #    fsynced, so a punched sid is always present in the map.
        compaction = self.compaction
        if (compaction is not None
                and current_sid in compaction.punched_sids
                and current_sid in compaction.source_to_new):
            return ("shadow", compaction,
                    compaction.source_to_new[current_sid])

        gen = self.generations[current_gen]
        return ("file", gen.fd, current_sid)

    # -- sessions ----------------------------------------------------------

    def open_session(self):
        session = Session(self)
        self.sessions.append(session)
        return session

    def _drop_session(self, session):
        if session in self.sessions:
            self.sessions.remove(session)
        gen = self.generations.get(session.gen_id)
        if gen is not None:
            gen.refs -= 1
            if gen.refs == 0 and gen.gen_id != self.active_generation:
                gen.raw.close()
                os.close(gen.fd)
                del self.generations[gen.gen_id]

    def close(self):
        for session in list(self.sessions):
            session.close()
        for gen in list(self.generations.values()):
            gen.raw.close()
            os.close(gen.fd)
        self.generations.clear()
        os.close(self._lock_fd)


# ---------------------------------------------------------------------------
# live compaction driver
# ---------------------------------------------------------------------------

class _LiveCompaction(object):
    FLUSH_SECTORS = 4 * 1024 * 1024 // SECTOR_SIZE      # 4 MiB per round

    def __init__(self, project, cfb, src_fd, src_file, shadow_fd, plan,
                 progress, crash_hook):
        self.project = project
        self.cfb = cfb
        self.src_fd = src_fd
        self.src_file = src_file
        self.shadow_fd = shadow_fd
        self.plan = plan
        self.progress = progress
        self.crash_hook = crash_hook
        self.source_to_new = {src: new for new, src in plan.copy_map.items()}
        self.punched_sids = set()
        self.bytes_since_flush = 0

    def run(self):
        self._punch_free_sectors()
        ordered = self.plan.ordered
        # On resume, every sector below the recorded high-water mark is
        # already durable in the shadow and was already punched in the
        # source.  Rebuild the routing set for those source sids.
        for index in range(min(self.progress, len(ordered))):
            new_sid, kind, payload = ordered[index]
            if kind == "copy":
                self.punched_sids.add(payload)

        # copy source sids written to the shadow but not yet punched.
        pending_punch = set()
        for index in range(len(ordered)):
            new_sid, kind, payload = ordered[index]
            if index < self.progress:
                continue
            data = self._materialize(kind, payload)
            self._write_shadow_sector(new_sid, data)
            if kind == "copy":
                pending_punch.add(payload)
            self.bytes_since_flush += SECTOR_SIZE
            if self.bytes_since_flush >= self.FLUSH_SECTORS * SECTOR_SIZE:
                self._flush_and_balance(index, pending_punch)
                pending_punch.clear()
            if self.crash_hook is not None:
                self.crash_hook("sector", index)
        self._flush_and_balance(len(ordered) - 1, pending_punch)
        if self.crash_hook is not None:
            self.crash_hook("before_commit", len(ordered))
        self.src_file.close()
        os.close(self.src_fd)

    def _punch(self, sids):
        # Hold the io lock and record the punch BEFORE releasing the blocks.
        # A reader that sees the sector as punched routes to the shadow copy
        # (already fsynced); a reader that saw it unpunched has finished its
        # read before we enter the lock.  Releasing blocks first would leave
        # a window where the metadata still says "present" but the read
        # returns zeros.
        with self.project.io_lock:
            new = [s for s in sids if s not in self.punched_sids]
            if not new:
                return
            self.punched_sids.update(new)
            punch_ranges(self.src_fd, new)

    def _punch_free_sectors(self):
        reclaim = list(self.plan.free_sids)
        reclaim.extend(getattr(self.plan, "orphan_big_sids", ()))
        self._punch(reclaim)
        if self.crash_hook is not None:
            self.crash_hook("after_free_punch", 0)

    def _materialize(self, kind, payload):
        if kind in ("bytes", "header"):
            return payload
        return _pread(self.src_fd, SECTOR_SIZE, (payload + 1) * SECTOR_SIZE)

    def _write_shadow_sector(self, new_sid, data):
        offset = 0 if new_sid == -1 else (new_sid + 1) * SECTOR_SIZE
        os.lseek(self.shadow_fd, offset, os.SEEK_SET)
        _write_all(self.shadow_fd, data)

    def _flush_and_balance(self, index, pending_punch):
        # make the shadow durable before any source block is released
        os.fsync(self.shadow_fd)
        self.progress = index + 1
        self.project.journal.progress = self.progress
        self.project.journal.save()
        self.bytes_since_flush = 0
        # every sid in pending_punch is now confirmed in the durable shadow
        self._punch(pending_punch)

    def read_routed(self, source_sid):
        if source_sid in self.punched_sids:
            new_sid = self.source_to_new[source_sid]
            return _pread(self.shadow_fd, SECTOR_SIZE,
                          (new_sid + 1) * SECTOR_SIZE)
        return _pread(self.src_fd, SECTOR_SIZE,
                      (source_sid + 1) * SECTOR_SIZE)

    def read_routed_sid(self, new_sid):
        """Read a sector already expressed in the new image's sid space."""
        return _pread(self.shadow_fd, SECTOR_SIZE,
                      (new_sid + 1) * SECTOR_SIZE)


# ---------------------------------------------------------------------------
# read session snapshot
# ---------------------------------------------------------------------------

class Session(object):
    def __init__(self, project):
        self.project = project
        self.gen_id = project.active_generation
        self.gen = project.generations[self.gen_id]
        self.gen.refs += 1
        self.closed = False
        self.name_snapshot = {}
        self._by_id = {}
        self._snapshot()

    def _snapshot(self):
        # freeze the rename view at open time
        renames = dict(self.project.journal.renames)
        for mob in self.gen.raw.mobs:
            self._by_id[mob.mob_id] = mob
            self.name_snapshot[mob.mob_id] = renames.get(
                mob.mob_id, mob.name
            )

    def mob_ids(self):
        return list(self._by_id.keys())

    def name(self, mob_id):
        return self.name_snapshot[_mob_key(mob_id)]

    def read_essence(self, mob_id, offset, length):
        info = self._by_id.get(_mob_key(mob_id))
        if info is None or info.essence_path is None:
            raise KeyError("mob has no embedded essence")
        if offset < 0 or offset > info.essence_size:
            raise ValueError("offset out of range")
        length = max(0, min(length, info.essence_size - offset))
        if info.is_mini:
            return self._read_mini(info, offset, length)
        return self._read_big(info, offset, length)

    def read_all_essence(self, mob_id):
        info = self._by_id[_mob_key(mob_id)]
        return self.read_essence(mob_id, 0, info.essence_size)

    def _sector_bytes(self, gen_id, sid):
        # Hold the io lock across resolution and the actual read so a
        # concurrent compaction cannot punch the resolved sector in between.
        with self.project.io_lock:
            kind, target, resolved_sid = self.project.resolve_for_read(
                gen_id, sid
            )
            if kind == "shadow":
                return target.read_routed_sid(resolved_sid)
            return _pread(target, SECTOR_SIZE,
                          (resolved_sid + 1) * SECTOR_SIZE)

    def _read_big(self, info, offset, length):
        out = bytearray()
        pos, remaining = offset, length
        while remaining:
            chain_index = pos // SECTOR_SIZE
            sid_offset = pos % SECTOR_SIZE
            src_sid = info.fat_chain[chain_index]
            take = min(remaining, SECTOR_SIZE - sid_offset)
            sector = self._sector_bytes(self.gen_id, src_sid)
            out += sector[sid_offset:sid_offset + take]
            pos += take
            remaining -= take
        return bytes(out)

    def _read_mini(self, info, offset, length):
        from .cfb_compact import MINI_SECTOR_SIZE
        out = bytearray()
        pos, remaining = offset, length
        while remaining:
            mini_index = pos // MINI_SECTOR_SIZE
            mini_offset = pos % MINI_SECTOR_SIZE
            mini_sid = info.fat_chain[mini_index]
            abs_pos = mini_sid * MINI_SECTOR_SIZE
            host_index = abs_pos // SECTOR_SIZE
            host_offset = abs_pos % SECTOR_SIZE
            host_sid = info.mini_host_chain[host_index]
            take = min(remaining, MINI_SECTOR_SIZE - mini_offset)
            sector = self._sector_bytes(self.gen_id, host_sid)
            out += sector[host_offset + mini_offset:
                          host_offset + mini_offset + take]
            pos += take
            remaining -= take
        return bytes(out)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.project._drop_session(self)


def _mob_key(mob_id):
    if isinstance(mob_id, (bytes, bytearray)):
        if len(mob_id) != 32:
            raise ValueError("mob id must be 32 bytes")
        return bytes(mob_id)
    raw = getattr(mob_id, "bytes_le", None)
    if raw is not None:
        return bytes(raw)
    raise TypeError("expected MobID or 32 raw bytes")


CFB_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _validate_supported(path):
    """Reject anything outside the supported pyaaf2 4 KiB scope."""
    with open(path, "rb") as f:
        header = f.read(SECTOR_SIZE)
    if len(header) < 76 or header[:8] != CFB_MAGIC:
        raise CompactPlanError("not a Compound File Binary image: %s" % path)
    sector_shift = struct.unpack_from("<H", header, 30)[0]
    if sector_shift != 12:  # 2**12 == 4096
        raise CompactPlanError(
            "only pyaaf2 4096 byte sector AAF files are supported "
            "(sector shift=%d)" % sector_shift
        )
    mini_shift = struct.unpack_from("<H", header, 32)[0]
    major = struct.unpack_from("<H", header, 26)[0]
    if mini_shift != 6 or major != 4:
        raise CompactPlanError(
            "only pyaaf2 v4, 64 byte mini-sector AAF files are supported"
        )


def open_project(path):
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    _validate_supported(path)
    return Project(path)
