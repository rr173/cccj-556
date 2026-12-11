"""
Low level, crash recoverable CFB compaction for pyaaf2 4 KiB AAF files.

This module takes a readable source CFB image and emits a fully compacted
image through a writer callback, remapping every live sector so that
FREESECT holes left by deleted objects disappear.

The emitted image is a faithful reorganization of the source:

* surviving streams keep their exact bytes (optional Name rewrites aside),
* MobID / property / strong reference streams are copied verbatim,
* directory entry ids of surviving objects are preserved,
* orphaned directory entries left behind by pyaaf2's detach based ``pop()``
  are removed (deleted objects cannot reappear), and the affected red/black
  trees are rebuilt as balanced all-black binary search trees,
* the mini stream and mini FAT are repacked without their free slots,
* FAT/DIFAT are regenerated for the new, smaller sector count.

Emission is deterministic: the same source always produces the same new sid
to source sid mapping, so a killed run resumes by re-reading already emitted
sectors from the partial shadow instead of source sectors that may have been
punched out of the source file.
"""

from __future__ import annotations

import struct

from aaf2.cfb import (
    DIFSECT,
    ENDOFCHAIN,
    FATSECT,
    FREESECT,
)
from .aaf_meta import parse_index_stream

SECTOR_SIZE = 4096
MINI_SECTOR_SIZE = 64
MINI_PER_FAT = SECTOR_SIZE // MINI_SECTOR_SIZE          # 64
FAT_ENTRIES = SECTOR_SIZE // 4                          # 1024
HEADER_DIFAT_ENTRIES = 109
MIN_STREAM_MAX = 4096
NAME_PID = 0x4402

# CFB range lock sector for 4 KiB sectors; images must stay below it.
RANGELOCKSECT = (0x7FFFFF00 // 4096) - 1

# CFB header field offsets (standard Compound File Binary layout).
HDR_DIR_COUNT = 40
HDR_FAT_COUNT = 44
HDR_DIR_START = 48
HDR_TRANSACTION_SIG = 52
HDR_MINI_STREAM_MAX = 56
HDR_MINIFAT_START = 60
HDR_MINIFAT_COUNT = 64
HDR_DIFAT_START = 68
HDR_DIFAT_COUNT = 72
HDR_DIFAT_ARRAY = 76

PROP_HEADER = struct.Struct("<BBH")
PROP_ENTRY = struct.Struct("<HHH")

CONTENT_PATH = "/Header-2/Content-3b03"
MOBS_DIR = "Mobs-1901"
MOBS_INDEX = "Mobs-1901 index"
ED_DIR = "EssenceData-1902"
ED_INDEX = "EssenceData-1902 index"


class CompactPlanError(Exception):
    pass


# ---------------------------------------------------------------------------
# properties stream Name rewriter
# ---------------------------------------------------------------------------

def _parse_properties(blob):
    byte_order, version, entry_count = PROP_HEADER.unpack_from(blob, 0)
    if byte_order != 0x4C:
        raise CompactPlanError("only little endian property streams supported")
    headers = []
    pos = PROP_HEADER.size
    for _ in range(entry_count):
        pid, fmt, size = PROP_ENTRY.unpack_from(blob, pos)
        headers.append([pid, fmt, size])
        pos += PROP_ENTRY.size
    data = []
    for pid, fmt, size in headers:
        data.append(blob[pos:pos + size])
        pos += size
    if pos != len(blob):
        raise CompactPlanError("properties stream size mismatch")
    return version, headers, data


def _build_properties(version, headers, data):
    out = bytearray()
    out += PROP_HEADER.pack(0x4C, version, len(headers))
    for (pid, fmt, _old_size), chunk in zip(headers, data):
        out += PROP_ENTRY.pack(pid, fmt, len(chunk))
    for chunk in data:
        out += chunk
    return bytes(out)


def rewrite_properties_name(blob, new_name):
    """Return a properties stream blob with its Name property replaced."""
    version, headers, data = _parse_properties(blob)
    encoded = new_name.encode("utf-16le") + b"\x00\x00"
    for i, (pid, fmt, size) in enumerate(headers):
        if pid == NAME_PID:
            data[i] = encoded
            break
    else:
        raise CompactPlanError("object has no Name property to rewrite")
    return _build_properties(version, headers, data)


# ---------------------------------------------------------------------------
# raw directory entry helpers (128 byte slots)
# ---------------------------------------------------------------------------

def _raw_name(slot):
    name_size = struct.unpack_from("<H", slot, 64)[0]
    if name_size == 0:
        return None
    name_size = min(name_size, 64)
    raw = slot[:name_size].rstrip(b"\x00")
    if len(raw) % 2:
        raw = raw[:-1]
    return raw.decode("utf-16le", errors="replace")


def _entry_lt(name_a, name_b):
    # mirrors DirEntry.__lt__ in pyaaf2: shorter names sort first, then a
    # case insensitive text comparison.
    if len(name_a) == len(name_b):
        return name_a.upper() < name_b.upper()
    return len(name_a) < len(name_b)


def _build_balanced_tree(slots, dir_ids):
    """
    Rebuild left/right/child pointers for one folder's child set.

    ``slots`` maps dir id -> 128 byte mutable slot.  ``dir_ids`` are the
    surviving children, already reachable by name.  Produces a balanced,
    all-black binary search tree and returns the root dir id (or None).
    """
    ordered = sorted(dir_ids, key=lambda d: _sort_key(slots[d]))
    for d in ordered:
        # only the rb-tree sibling links belong to the folder tree; the
        # child pointer at offset 76 links a storage to its own children and
        # must never be touched by a parent tree rebuild.
        struct.pack_into("<II", slots[d], 68, FREESECT, FREESECT)
        slots[d][67] = 0x01  # black

    if not ordered:
        return None

    def build(lo, hi):
        if lo > hi:
            return None
        mid = (lo + hi) // 2
        node = ordered[mid]
        left = build(lo, mid - 1)
        right = build(mid + 1, hi)
        struct.pack_into(
            "<II", slots[node], 68,
            left if left is not None else FREESECT,
            right if right is not None else FREESECT,
        )
        return node

    return build(0, len(ordered) - 1)


def _sort_key(slot):
    name = _raw_name(slot) or ""
    return (len(name), name.upper())


def _is_set_member(name, prefix):
    """True for names shaped exactly like ``prefix{hex}``."""
    head = prefix + "{"
    if not name.startswith(head) or not name.endswith("}"):
        return False
    middle = name[len(head):-1]
    if not middle:
        return False
    try:
        int(middle, 16)
    except ValueError:
        return False
    return True


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------

class CompactPlan(object):
    def __init__(self, cfb, name_overrides=None):
        self.cfb = cfb
        # name overrides: storage dir path -> new name
        self.name_overrides = dict(name_overrides or ())

        self.source_sector_count = len(cfb.fat)
        if self.source_sector_count > RANGELOCKSECT:
            raise CompactPlanError(
                "image exceeds the 4 KiB CFB range lock sector limit"
            )
        self._read_all_dir_slots()
        self._find_live_and_orphan_entries()
        self._classify_source()
        self._pack_mini_stream()
        self._assign_new_sids()
        self._build_fat_and_difat()
        self._build_directory_sectors()
        self._build_emissions()

    # -- directory inventory ----------------------------------------------

    def _read_all_dir_slots(self):
        cfb = self.cfb
        self.dir_chain = list(cfb.dir_fat_chain)
        blob = bytearray()
        for sid in self.dir_chain:
            blob += cfb.read_sector_data(sid)
        self.entries_per_sector = SECTOR_SIZE // 128
        self.dir_slot_count = len(blob) // 128
        self.slots = {
            i: bytearray(blob[i * 128:(i + 1) * 128])
            for i in range(self.dir_slot_count)
        }

    def _index_local_keys(self, parent_entry, index_name):
        index_entry = parent_entry.get(index_name)
        if index_entry is None:
            return {}
        stream = self.cfb.open(index_entry, "r")
        _key_size, refs = parse_index_stream(stream.read())
        return refs

    def _find_live_and_orphan_entries(self):
        """
        Decide which directory entries belong to surviving AAF objects.

        pyaaf2 detaches deleted Mobs/EssenceData without removing their CFB
        storages, so the strong reference set index streams are the
        authority on which child storages are live.
        """
        cfb = self.cfb
        content = cfb.find(CONTENT_PATH)
        if content is None:
            raise CompactPlanError("ContentStorage not found")

        mob_refs = self._index_local_keys(content, MOBS_INDEX)
        ed_refs = self._index_local_keys(content, ED_INDEX)
        mob_live = {
            "%s{%x}" % (MOBS_DIR, local_key)
            for local_key in mob_refs.values()
        }
        ed_live = {
            "%s{%x}" % (ED_DIR, local_key)
            for local_key in ed_refs.values()
        }

        # Walk the single Content red/black tree once.  Set member storages
        # whose name is absent from the matching index are the detached
        # (deleted) objects; everything else stays live.  The rb pointers of
        # a detached node still reach live nodes, so liveness is decided
        # purely from the name/index comparison, never by subtree walks
        # rooted at an orphan.
        orphan_set_roots = []
        live_set_roots = []
        for child in cfb.listdir(content):
            if _is_set_member(child.name, MOBS_DIR):
                if child.name in mob_live:
                    live_set_roots.append(child)
                else:
                    orphan_set_roots.append(child)
            elif _is_set_member(child.name, ED_DIR):
                if child.name in ed_live:
                    live_set_roots.append(child)
                else:
                    orphan_set_roots.append(child)

        # Everything reachable from a live set storage (its own child
        # streams/indices) is live.  Orphan storages contribute their own
        # descendants only via direct parent links, never rb neighbors.
        self.live_dir_ids = set()
        for entry in live_set_roots:
            self._mark_descendants(entry.dir_id, self.live_dir_ids)
        # Content itself and the rest of the tree are live bookkeeping.
        self.orphan_dir_ids = set()
        for entry in orphan_set_roots:
            self._mark_descendants(
                entry.dir_id, self.orphan_dir_ids,
                stop_at=self.live_dir_ids,
            )

        # the Content folder's tree is rebuilt when it lost children
        self.rebuilt_parents = set()
        if self.orphan_dir_ids:
            self.rebuilt_parents.add(content.dir_id)

    def _mark_descendants(self, root_id, target, stop_at=None):
        """Mark a storage's own descendants (parent links, not rb links)."""
        cfb = self.cfb
        stack = [root_id]
        while stack:
            dir_id = stack.pop()
            if dir_id in target:
                continue
            if stop_at is not None and dir_id in stop_at:
                continue
            target.add(dir_id)
            entry = cfb.read_dir_entry(dir_id)
            if entry is None or not entry.isdir():
                continue
            for child in cfb.listdir(entry):
                stack.append(child.dir_id)

    def _is_live_stream(self, entry):
        # every stream entry lives below some storage; orphan subtrees are
        # wholly excluded.
        parent = entry.parent
        while parent is not None:
            if parent.dir_id in self.orphan_dir_ids:
                return False
            parent = parent.parent
        return True

    # -- source classification --------------------------------------------

    def _classify_source(self):
        cfb = self.cfb
        fat = cfb.fat

        self.fat_sids = []
        for _t, _i, sid in cfb.iter_difat():
            if isinstance(sid, int) and sid < self.source_sector_count:
                if fat[sid] == FATSECT:
                    self.fat_sids.append(sid)

        self.difat_sids = list(cfb.difat_chain)
        self.minifat_chain = list(cfb.minifat_chain)
        self.mini_stream_chain = list(cfb.mini_stream_chain)

        self.big_streams = []   # (DirEntry, [fat sids])
        self.mini_streams = []  # (DirEntry, [mini sids])
        orphan_big_sids = set()
        for root, storages, streams in cfb.walk():
            for entry in streams:
                if not self._is_live_stream(entry):
                    # sectors still chained from a detached storage are
                    # reclaimed together with the FREESECT holes.
                    if (entry.byte_size >= MIN_STREAM_MAX
                            and entry.sector_id is not None):
                        orphan_big_sids.update(
                            cfb.get_fat_chain(entry.sector_id, False)
                        )
                    continue
                if entry.byte_size >= MIN_STREAM_MAX and entry.sector_id is not None:
                    chain = cfb.get_fat_chain(entry.sector_id, False)
                    self.big_streams.append((entry, chain))
                elif entry.byte_size < MIN_STREAM_MAX and entry.sector_id is not None:
                    chain = cfb.get_fat_chain(entry.sector_id, True)
                    self.mini_streams.append((entry, chain))

        accounted = set()
        for chain in (self.fat_sids, self.difat_sids, self.dir_chain,
                      self.minifat_chain, self.mini_stream_chain):
            for sid in chain:
                accounted.add(sid)
        for _entry, chain in self.big_streams:
            accounted.update(chain)

        self.free_sids = [i for i, v in enumerate(fat) if v == FREESECT]
        # orphan-owned big-stream sectors are not FREESECT in the FAT but
        # belong to deleted objects; punch them as well.
        self.orphan_big_sids = sorted(
            sid for sid in orphan_big_sids if sid not in accounted
        )
        # Every non free, non metadata sector must belong either to a live
        # stream or to a detached storage being reclaimed.  ENDOFCHAIN values
        # appear both on metadata chains and on orphaned data chain tails, so
        # membership (not the FAT marker) is the authority here.
        reclaimable = set(self.free_sids) | set(self.orphan_big_sids)
        unaccounted = [
            i for i in range(self.source_sector_count)
            if i not in accounted and i not in reclaimable
        ]
        if unaccounted:
            raise CompactPlanError(
                "unclassified sectors in source image: %s" % unaccounted[:8]
            )

    # -- mini stream repacking --------------------------------------------

    def _read_mini_stream_bytes(self, entry, chain):
        cfb = self.cfb
        raw = bytearray()
        for mini_sid in chain:
            pos = mini_sid * MINI_SECTOR_SIZE
            fat_index = pos // SECTOR_SIZE
            offset = pos % SECTOR_SIZE
            fat_sid = cfb.mini_stream_chain[fat_index]
            sector = cfb.read_sector_data(fat_sid)
            raw += sector[offset:offset + MINI_SECTOR_SIZE]
        return bytes(raw[:entry.byte_size])

    def _pack_mini_stream(self):
        packed_slots = []
        self.mini_layout = {}
        new_minifat = []

        stream_blobs = []
        for entry, chain in self.mini_streams:
            blob = self._read_mini_stream_bytes(entry, chain)
            parent_path = entry.parent.path() if entry.parent is not None else ""
            if entry.name == "properties" and parent_path in self.name_overrides:
                blob = rewrite_properties_name(
                    blob, self.name_overrides[parent_path]
                )
            stream_blobs.append((entry, blob))

        for entry, blob in stream_blobs:
            count = (len(blob) + MINI_SECTOR_SIZE - 1) // MINI_SECTOR_SIZE
            start = len(packed_slots)
            padded = blob + b"\x00" * (count * MINI_SECTOR_SIZE - len(blob))
            for k in range(count):
                packed_slots.append(
                    padded[k * MINI_SECTOR_SIZE:(k + 1) * MINI_SECTOR_SIZE]
                )
            self.mini_layout[entry.path()] = (start, count)
            for k in range(count):
                new_minifat.append(
                    ENDOFCHAIN if k == count - 1 else start + k + 1
                )

        self.new_minifat = new_minifat
        self.packed_mini_slots = packed_slots

        # FAT sectors backing the mini stream itself.  Each 4 KiB sector
        # holds SECTOR_SIZE / MINI_SECTOR_SIZE (=64) mini slots, i.e. the
        # raw 64 byte mini sectors concatenated.
        ministream_sector_count = (
            (len(packed_slots) + MINI_PER_FAT - 1) // MINI_PER_FAT
        )
        self.new_ministream_sectors = []
        for i in range(ministream_sector_count):
            sector = bytearray(SECTOR_SIZE)
            start = i * MINI_PER_FAT
            end = min(start + MINI_PER_FAT, len(packed_slots))
            for j in range(start, end):
                sector[(j - start) * MINI_SECTOR_SIZE:
                       (j - start + 1) * MINI_SECTOR_SIZE] = packed_slots[j]
            # remaining mini slots stay zero filled
            self.new_ministream_sectors.append(bytes(sector))

        # mini FAT sectors: one entry per mini slot, FAT_ENTRIES (=1024)
        # entries per 4 KiB sector.
        self.new_minifat_sectors = []
        minifat_sector_count = (
            (len(new_minifat) + FAT_ENTRIES - 1) // FAT_ENTRIES
        )
        for i in range(minifat_sector_count):
            sector = bytearray(SECTOR_SIZE)
            start = i * FAT_ENTRIES
            end = min(start + FAT_ENTRIES, len(new_minifat))
            for j in range(start, end):
                struct.pack_into("<I", sector, (j - start) * 4, new_minifat[j])
            for j in range(end - start, FAT_ENTRIES):
                struct.pack_into("<I", sector, j * 4, FREESECT)
            self.new_minifat_sectors.append(bytes(sector))

    # -- sid assignment ----------------------------------------------------

    def _assign_new_sids(self):
        self.next_sid = 0
        self.copy_map = {}       # new sid -> source sid
        self.synth = {}          # new sid -> sector bytes

        # directory sectors are fully rebuilt, never copied verbatim.
        self.new_dir_chain = []
        for _src_sid in self.dir_chain:
            self.new_dir_chain.append(self._alloc_placeholder())

        self.new_minifat_chain = [
            self._alloc_bytes(payload) for payload in self.new_minifat_sectors
        ]
        self.new_ministream_chain = [
            self._alloc_bytes(payload) for payload in self.new_ministream_sectors
        ]

        self.big_layout = {}  # entry path -> (new start sid, count)
        for entry, src_chain in self.big_streams:
            new_chain = [self._alloc_copy(src_sid) for src_sid in src_chain]
            self.big_layout[entry.path()] = (new_chain[0], len(new_chain))

        self.data_sid_count = self.next_sid

    def _alloc_placeholder(self):
        new_sid = self.next_sid
        self.next_sid += 1
        return new_sid

    def _alloc_copy(self, src_sid):
        new_sid = self.next_sid
        self.next_sid += 1
        self.copy_map[new_sid] = src_sid
        return new_sid

    def _alloc_bytes(self, payload):
        new_sid = self.next_sid
        self.next_sid += 1
        self.synth[new_sid] = payload
        return new_sid

    # -- FAT / DIFAT -------------------------------------------------------

    def _build_fat_and_difat(self):
        data_count = self.data_sid_count
        fat_count = 1
        while True:
            difat_count = 0 if fat_count <= HEADER_DIFAT_ENTRIES else (
                (fat_count - HEADER_DIFAT_ENTRIES + FAT_ENTRIES - 2)
                // (FAT_ENTRIES - 1)
            )
            capacity = fat_count * FAT_ENTRIES
            if capacity >= data_count + fat_count + difat_count:
                break
            fat_count += 1

        total = data_count + fat_count + difat_count
        fat_length = fat_count * FAT_ENTRIES
        fat = [FREESECT] * fat_length

        def link(chain):
            for i, sid in enumerate(chain):
                fat[sid] = chain[i + 1] if i + 1 < len(chain) else ENDOFCHAIN

        link(self.new_dir_chain)
        link(self.new_minifat_chain)
        link(self.new_ministream_chain)
        for _path, (start, count) in self.big_layout.items():
            for k in range(count):
                fat[start + k] = (
                    start + k + 1 if k + 1 < count else ENDOFCHAIN
                )

        fat_sids = list(range(data_count, data_count + fat_count))
        for sid in fat_sids:
            fat[sid] = FATSECT
        difat_sids = list(range(data_count + fat_count, total))
        for sid in difat_sids:
            fat[sid] = DIFSECT

        self.new_fat = fat
        self.new_fat_sids = fat_sids
        self.new_difat_sids = difat_sids
        self.new_total_sids = total
        self.fat_length = fat_length

        self.header_difat = [FREESECT] * HEADER_DIFAT_ENTRIES
        for i, sid in enumerate(fat_sids[:HEADER_DIFAT_ENTRIES]):
            self.header_difat[i] = sid
        self.difat_sector_payloads = []
        extra = fat_sids[HEADER_DIFAT_ENTRIES:]
        if extra:
            per = FAT_ENTRIES - 1
            chunks = [extra[i:i + per] for i in range(0, len(extra), per)]
            for i, chunk in enumerate(chunks):
                sector = [FREESECT] * FAT_ENTRIES
                sector[:len(chunk)] = chunk
                sector[-1] = (
                    difat_sids[i + 1] if i + 1 < len(chunks) else ENDOFCHAIN
                )
                self.difat_sector_payloads.append(sector)
            assert len(self.difat_sector_payloads) == len(difat_sids)

    # -- directory sectors -------------------------------------------------

    def _build_directory_sectors(self):
        cfb = self.cfb
        slots = self.slots

        # 1. capture surviving children of every rebuilt folder before any
        # slot is erased (cfb.listdir still reflects the source tree).
        rebuilt_children = {}
        for parent_id in self.rebuilt_parents:
            parent_entry = cfb.read_dir_entry(parent_id)
            rebuilt_children[parent_id] = [
                child.dir_id for child in cfb.listdir(parent_entry)
                if child.dir_id not in self.orphan_dir_ids
            ]

        # 2. erase orphaned entries completely.
        for dir_id in self.orphan_dir_ids:
            slots[dir_id] = bytearray(128)

        # 3. patch stream location metadata for repacked/moved streams.
        sector_patch = {0: (
            self.new_ministream_chain[0] if self.new_ministream_chain else None
        )}
        for entry, _chain in self.mini_streams:
            start, _count = self.mini_layout[entry.path()]
            sector_patch[entry.dir_id] = start
        for entry, _chain in self.big_streams:
            start, _count = self.big_layout[entry.path()]
            sector_patch[entry.dir_id] = start
        for dir_id, value in sector_patch.items():
            struct.pack_into(
                "<I", slots[dir_id], 116,
                FREESECT if value is None else value
            )

        # root entry byte_size is the mini stream size: up to and including
        # its last used mini sector (matches pyaaf2's close() convention).
        if self.new_ministream_sectors:
            mini_stream_size = len(self.packed_mini_slots) * MINI_SECTOR_SIZE
            struct.pack_into("<Q", slots[0], 120, mini_stream_size)
        else:
            struct.pack_into("<Q", slots[0], 120, 0)

        # 4. rebuild the trees of folders that lost children.
        for parent_id, child_ids in rebuilt_children.items():
            root_id = _build_balanced_tree(slots, child_ids)
            struct.pack_into(
                "<I", slots[parent_id], 76,
                FREESECT if root_id is None else root_id
            )

        # 5. serialize into sectors and register as synthesized payloads.
        self.dir_sector_bytes = []
        for sector_index, new_sid in enumerate(self.new_dir_chain):
            base_id = sector_index * self.entries_per_sector
            payload = bytearray()
            for slot_index in range(self.entries_per_sector):
                dir_id = base_id + slot_index
                if dir_id < self.dir_slot_count:
                    payload += slots[dir_id]
                else:
                    payload += bytearray(128)
            self.synth[new_sid] = bytes(payload)
            self.dir_sector_bytes.append(bytes(payload))

    # -- emission list -----------------------------------------------------

    def _build_emissions(self):
        self.ordered = []
        for new_sid in range(self.data_sid_count):
            if new_sid in self.synth:
                self.ordered.append((new_sid, "bytes", self.synth[new_sid]))
            else:
                self.ordered.append((new_sid, "copy", self.copy_map[new_sid]))

        for i, fat_sid in enumerate(self.new_fat_sids):
            start = i * FAT_ENTRIES
            chunk = self.new_fat[start:start + FAT_ENTRIES]
            self.ordered.append(
                (fat_sid, "bytes", struct.pack("<%dI" % FAT_ENTRIES, *chunk))
            )

        for difat_sid, table in zip(self.new_difat_sids,
                                    self.difat_sector_payloads):
            self.ordered.append(
                (difat_sid, "bytes", struct.pack("<%dI" % FAT_ENTRIES, *table))
            )

        self.header = self._build_header()
        self.ordered.append((-1, "header", self.header))

    def _build_header(self):
        cfb = self.cfb
        cfb.f.seek(0)
        source_header = cfb.f.read(SECTOR_SIZE)
        header = bytearray(SECTOR_SIZE)
        header[:len(source_header)] = source_header

        struct.pack_into("<I", header, HDR_DIR_COUNT, len(self.new_dir_chain))
        struct.pack_into("<I", header, HDR_FAT_COUNT, len(self.new_fat_sids))
        struct.pack_into("<I", header, HDR_DIR_START, self.new_dir_chain[0])
        struct.pack_into(
            "<I", header, HDR_MINIFAT_START,
            self.new_minifat_chain[0] if self.new_minifat_chain else FREESECT
        )
        struct.pack_into(
            "<I", header, HDR_MINIFAT_COUNT, len(self.new_minifat_chain)
        )
        struct.pack_into(
            "<I", header, HDR_DIFAT_START,
            self.new_difat_sids[0] if self.new_difat_sids else FREESECT
        )
        struct.pack_into(
            "<I", header, HDR_DIFAT_COUNT, len(self.new_difat_sids)
        )
        for i, sid in enumerate(self.header_difat):
            struct.pack_into("<I", header, HDR_DIFAT_ARRAY + i * 4, sid)
        return bytes(header)

    # -- source sids the compacted image no longer needs -------------------

    def punchable_source_sids(self):
        live = set()
        for new_sid in range(self.data_sid_count):
            if new_sid not in self.synth:
                live.add(self.copy_map[new_sid])
        return [
            sid for sid in range(self.source_sector_count) if sid not in live
        ]
