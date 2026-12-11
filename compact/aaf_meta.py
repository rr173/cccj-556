"""
Minimal read only AAF metadata reader built directly on a file descriptor.

Sessions may outlive the directory entry of the image they were opened on
(a compacted image replaces the user path while the old inode is kept alive
by the open session fd).  pyaaf2 only opens paths, so the snapshot index is
built by parsing just what a session needs - MobID, Name and the location of
embedded essence - from the CFB structures through the open fd.

Only objects referenced by the AAF strong reference set index streams
(``Mobs-1901 index`` / ``EssenceData-1902 index``) are considered live:
pyaaf2's ``pop()`` detaches objects without removing their CFB storage, so
orphaned storages can exist and must not be reported as surviving objects.
"""

from __future__ import annotations

import io
import os
import struct

from aaf2.cfb import CompoundFileBinary

MOB_NAME_PID = 0x4402
MOB_ID_PID = 0x4401
ESSENCE_MOB_ID_PID = 0x2701

PROP_HEADER = struct.Struct("<BBH")
PROP_ENTRY = struct.Struct("<HHH")
# count(u32) next_free(u32) last_free(u32) key_pid(u16) key_size(u8) = 15 bytes
INDEX_HEADER = struct.Struct("<IIIHB")


class _RawMob(object):
    __slots__ = ("mob_id", "name", "storage_path", "dir_id",
                 "essence_path", "essence_size", "is_mini",
                 "fat_chain", "mini_host_chain")

    def __init__(self):
        self.mob_id = None
        self.name = None
        self.storage_path = None
        self.dir_id = None
        self.essence_path = None
        self.essence_size = 0
        self.is_mini = False
        self.fat_chain = []
        self.mini_host_chain = []


def _parse_properties(blob):
    """Return {pid: data_bytes} from an AAF properties stream."""
    if not blob:
        return {}
    byte_order, _version, entry_count = PROP_HEADER.unpack_from(blob, 0)
    if byte_order != 0x4C:
        raise ValueError("only little endian AAF properties are supported")
    headers = []
    pos = PROP_HEADER.size
    for _ in range(entry_count):
        pid, _fmt, size = PROP_ENTRY.unpack_from(blob, pos)
        headers.append((pid, size))
        pos += PROP_ENTRY.size
    result = {}
    for pid, size in headers:
        result[pid] = blob[pos:pos + size]
        pos += size
    return result


def _decode_string(raw):
    return raw.decode("utf-16le").rstrip("\x00")


def parse_index_stream(blob):
    """
    Parse a strong reference set index stream.

    Returns (key_size, {key_bytes: local_key}).
    """
    count, _next_free, _last_free, _key_pid, key_size = \
        INDEX_HEADER.unpack_from(blob, 0)
    if key_size not in (16, 32):
        raise ValueError("unexpected index key size %d" % key_size)
    pos = INDEX_HEADER.size
    refs = {}
    entry = struct.Struct("<II%ds" % key_size)
    for _ in range(count):
        local_key, ref_count, key = entry.unpack_from(blob, pos)
        pos += entry.size
        if ref_count != 1:
            raise ValueError("unexpected index ref count %d" % ref_count)
        refs[bytes(key)] = local_key
    return key_size, refs


class RawImage(object):
    """Read only, fd based view of one compacted AAF image."""

    def __init__(self, fd):
        self.fd = fd
        # dup the fd: the CompoundFileBinary file object is closed on
        # RawImage.close, the session keeps its own independent descriptor.
        self.dup_fd = os.dup(fd)
        self.fileobj = io.open(self.dup_fd, "rb", closefd=True)
        self.cfb = CompoundFileBinary(self.fileobj, "rb")
        self.mobs = []
        self._by_id = {}
        self.live_dir_ids = set()
        self._build()

    def close(self):
        self.cfb = None
        try:
            self.fileobj.close()
        except OSError:
            pass

    def _read_stream(self, entry):
        return self.cfb.open(entry, "r").read()

    def _read_index(self, parent_storage, index_name):
        index_entry = parent_storage.get(index_name)
        if index_entry is None:
            return {}
        _key_size, refs = parse_index_stream(self._read_stream(index_entry))
        return refs

    def _build(self):
        cfb = self.cfb
        content = cfb.find("/Header-2/Content-3b03")
        if content is None:
            raise ValueError("ContentStorage not found in AAF image")

        mob_refs = self._read_index(content, "Mobs-1901 index")
        ed_refs = self._read_index(content, "EssenceData-1902 index")

        # essence data indexed by mob id
        essence_by_mob = {}
        for key_bytes, local_key in ed_refs.items():
            storage_name = "EssenceData-1902{%x}" % local_key
            ed_storage = content.get(storage_name)
            if ed_storage is None:
                continue
            data_entry = ed_storage.get("Data-2702")
            if data_entry is not None:
                essence_by_mob[key_bytes] = data_entry
            self.live_dir_ids.add(ed_storage.dir_id)
            self._collect_child_dir_ids(ed_storage)

        for key_bytes, local_key in mob_refs.items():
            storage_name = "Mobs-1901{%x}" % local_key
            mob_storage = content.get(storage_name)
            if mob_storage is None:
                continue
            props_entry = mob_storage.get("properties")
            if props_entry is None:
                continue
            props = _parse_properties(self._read_stream(props_entry))
            mob = _RawMob()
            mob.mob_id = key_bytes
            name_raw = props.get(MOB_NAME_PID)
            mob.name = _decode_string(name_raw) if name_raw else ""
            mob.storage_path = mob_storage.path()
            mob.dir_id = mob_storage.dir_id
            self.live_dir_ids.add(mob_storage.dir_id)
            self._collect_child_dir_ids(mob_storage)

            data_entry = essence_by_mob.get(key_bytes)
            if data_entry is not None:
                mob.essence_path = data_entry.path()
                mob.essence_size = data_entry.byte_size
                mob.is_mini = data_entry.byte_size < cfb.min_stream_max_size
                mob.fat_chain = cfb.get_fat_chain(
                    data_entry.sector_id, mob.is_mini
                )
                if mob.is_mini:
                    mob.mini_host_chain = list(cfb.mini_stream_chain)
            self.mobs.append(mob)
            self._by_id[key_bytes] = mob

    def _collect_child_dir_ids(self, storage_entry):
        """Mark every descendant dir id of a live storage as live."""
        cfb = self.cfb
        stack = [storage_entry]
        while stack:
            current = stack.pop()
            child = current.child()
            if child is None:
                continue
            for entry in cfb.listdir(current):
                self.live_dir_ids.add(entry.dir_id)
                if entry.isdir():
                    stack.append(entry)

    def get(self, mob_id):
        return self._by_id.get(bytes(mob_id))
