"""
Minimal hand built OP-Atom MXF fixtures for the selective linking tests.

No ffmpeg or real media is required: only the metadata records that
pyaaf2's MXF parser consumes are emitted. The byte layout produced here is
deliberately simple and fully controlled so individual records can be
mangled to simulate corruption.
"""
from __future__ import (
    unicode_literals,
    absolute_import,
    print_function,
    division,
    )

import os
import struct
import uuid

from aaf2.auid import AUID
from aaf2.mobid import MobID

# ---- class keys (16 byte universal labels, big endian) -------------------

PREFACE_KEY = AUID("060e2b34-0253-0101-0d01-010101012f00")
CONTENT_STORAGE_KEY = AUID("060e2b34-0253-0101-0d01-010101011800")
MATERIAL_PACKAGE_KEY = AUID("060e2b34-0253-0101-0d01-010101013600")
SOURCE_PACKAGE_KEY = AUID("060e2b34-0253-0101-0d01-010101013700")
TIMELINE_TRACK_KEY = AUID("060e2b34-0253-0101-0d01-010101013b00")
STATIC_TRACK_KEY = AUID("060e2b34-0253-0101-0d01-010101013a00")
SEQUENCE_KEY = AUID("060e2b34-0253-0101-0d01-010101010f00")
SOURCE_CLIP_KEY = AUID("060e2b34-0253-0101-0d01-010101011100")
TIMECODE_KEY = AUID("060e2b34-0253-0101-0d01-010101011400")
FILLER_KEY = AUID("060e2b34-0253-0101-0d01-010101010900")
PCM_DESCRIPTOR_KEY = AUID("060e2b34-0253-0101-0d01-010101014800")
CDCI_DESCRIPTOR_KEY = AUID("060e2b34-0253-0101-0d01-010101012800")
RGBA_DESCRIPTOR_KEY = AUID("060e2b34-0253-0101-0d01-010101012900")
ESSENCE_DATA_KEY = AUID("060e2b34-0253-0101-0d01-010101012300")
NETWORK_LOCATOR_KEY = AUID("060e2b34-0253-0101-0d01-010101013200")

HEADER_PARTITION_KEY = AUID("060e2b34-0205-0101-0d01-020101020400")
PRIMER_KEY = AUID("060e2b34-0205-0101-0d01-020101050100")

# OP-Atom operational pattern label
OP_ATOM_UL = AUID("060e2b34-04010102-0d010201-10110000")

# DataDef ULs as stored in MXF (big endian); decode_datadef reverses them
DATADEF_PICTURE = AUID("060e2b34-04010101-01030202-01000000")
DATADEF_SOUND = AUID("060e2b34-04010101-01030202-02000000")
DATADEF_TIMECODE = AUID("060e2b34-04010101-01030201-01000000")


def ber_encode(length):
    if length < 0x80:
        return struct.pack(">B", length)
    out = b""
    value = length
    while value:
        out = struct.pack(">B", value & 0xff) + out
        value >>= 8
    return struct.pack(">B", 0x80 | len(out)) + out


def klv(key, value):
    return bytes(key.bytes_be) + ber_encode(len(value)) + value


# ---- local tag numbers used by the parser -------------------------------

TAGS = {
    'InstanceUID': 0x3c0a,
    'ContentStorage': 0x3b03,
    'OperationalPattern': 0x3b09,
    'Packages': 0x1901,
    'EssenceContainerData': 0x1902,
    'MobID': 0x4401,
    'Name': 0x4402,
    'Slots': 0x4403,
    'Descriptor': 0x4701,
    'SlotID': 0x4801,
    'SlotName': 0x4802,
    'PhysicalTrackNumber': 0x4804,
    'Segment': 0x4803,
    'EditRate': 0x4b01,
    'Origin': 0x4b02,
    'DataDef': 0x0201,
    'Length': 0x0202,
    'Components': 0x1001,
    'SourceID': 0x1101,
    'SourceMobSlotID': 0x1102,
    'StartTime': 0x1201,
    'TimecodeStart': 0x1501,
    'FPS': 0x1502,
    'Drop': 0x1503,
    'ContainerFormat': 0x3004,
    'SampleRate': 0x3001,
    'DescriptorLength': 0x3002,
    'LinkedSlotID': 0x3006,
    'AudioSamplingRate': 0x3d03,
    'Channels': 0x3d07,
    'QuantizationBits': 0x3d01,
    'BlockAlign': 0x3d0a,
    'AverageBPS': 0x3d09,
    'ComponentWidth': 0x3301,
    'HorizontalSubsampling': 0x3302,
    'VerticalSubsampling': 0x3308,
    'ImageAspectRatio': 0x320e,
    'StoredWidth': 0x3203,
    'StoredHeight': 0x3202,
    'FrameLayout': 0x320c,
    'VideoLineMap': 0x320d,
    'PixelLayout': 0x3401,
    'EssenceDataMobID': 0x2701,
    'Locator': 0x2f01,
    'URLString': 0x4001,
}


def tag_value(tag, data):
    return struct.pack(">HH", tag, len(data)) + data


def auid_value(auid):
    return bytes(auid.bytes_be)


def strong_ref(auid):
    return auid_value(auid)


def strong_ref_array(refs):
    out = struct.pack(">II", len(refs), 4 + len(refs) * 16)
    for ref in refs:
        out += auid_value(ref)
    return out


def mobid_bytes(mob_id):
    # The first 16 bytes (SMPTE label) are plain bytes. The material UUID
    # is stored as an MXF GUID: first three UUID fields big endian on disk,
    # which pyaaf2's decode_mob_id reinterprets into the little endian AUID
    # layout used by MobID.
    label = bytes(mob_id.bytes_le[:16])
    material = bytes(AUID(bytes_le=mob_id.bytes_le[16:]).bytes_be)
    return label + material


def rational(num, den):
    return struct.pack(">II", num, den)


def utf16be(text):
    return text.encode("utf-16be") + b"\x00\x00"


def u16(v):
    return struct.pack(">H", v)


def u32(v):
    return struct.pack(">I", v)


def u64(v):
    return struct.pack(">Q", v)


def s64(v):
    return struct.pack(">q", v)


def u8(v):
    return struct.pack(">B", v)


def new_instance_auid():
    return AUID(int=uuid.uuid4().int)


def new_mob_id():
    return MobID.new()


class Record(object):
    """A metadata record with a class key, an instance id and local tags."""

    def __init__(self, class_key, instance_id=None):
        self.class_key = class_key
        self.instance_id = instance_id or new_instance_auid()
        self.fields = []

    def set(self, name, data):
        self.fields.append((TAGS[name], data))
        return self

    def set_auid(self, name, value):
        return self.set(name, auid_value(value))

    def set_ref(self, name, record_or_auid):
        if isinstance(record_or_auid, Record):
            return self.set(name, strong_ref(record_or_auid.instance_id))
        return self.set(name, strong_ref(record_or_auid))

    def set_refs(self, name, records):
        return self.set(
            name, strong_ref_array([r.instance_id for r in records]))

    def set_mobid(self, name, mob_id):
        return self.set(name, mobid_bytes(mob_id))

    def value(self):
        out = tag_value(TAGS['InstanceUID'], auid_value(self.instance_id))
        for tag, data in self.fields:
            out += tag_value(tag, data)
        return out

    def klv(self):
        return klv(self.class_key, self.value())


def primer_pack(records):
    """Build a primer mapping every local tag used to a 16 byte UID."""
    used_tags = {TAGS['InstanceUID']}
    for record in records:
        for tag, _ in record.fields:
            used_tags.add(tag)

    items = sorted(used_tags)
    value = struct.pack(">II", len(items), 18)
    for i, tag in enumerate(items):
        # unique 16 byte UID per tag; content does not matter for parsing
        uid = AUID(int=(0x060e2b34010101010000000000000000 + tag))
        value += struct.pack(">H", tag) + bytes(uid.bytes_be)
    return klv(PRIMER_KEY, value)


def header_partition(header_byte_count, index_byte_count=0, kag=1):
    # 11 fixed fields totalling 60 bytes, then the operational pattern AUID:
    # major(u16) minor(u16) kag(u32) this(u64) prev(u64) footer(u64)
    # headerByteCount(u64) indexByteCount(u64) indexSID(u32) bodyOffset(u64)
    # bodySID(u32)
    value = struct.pack(">HHIQQQQQIQI", 1, 3, kag, 0, 0, 0,
                        header_byte_count, index_byte_count, 0, 0, 1)
    # pyaaf2 reads the operational pattern as a plain big endian AUID
    value += bytes(OP_ATOM_UL.bytes_be)
    return klv(HEADER_PARTITION_KEY, value)


def mxf_guid_bytes(auid):
    # canonical big endian layout: 4-2-2-8
    return bytes(auid.bytes_be)


def make_timecode(start=0, fps=24, drop=False, length=10,
                  datadef=DATADEF_TIMECODE):
    tc = Record(TIMECODE_KEY)
    tc.set('DataDef', auid_value(datadef))
    tc.set('Length', u64(length))
    tc.set('TimecodeStart', u64(start))
    tc.set('FPS', u16(fps))
    tc.set('Drop', u8(1 if drop else 0))
    return tc


def make_filler(length, datadef=DATADEF_PICTURE):
    f = Record(FILLER_KEY)
    f.set('DataDef', auid_value(datadef))
    f.set('Length', u64(length))
    return f


def make_source_clip(source_mob_id, slot_id, start, length, datadef):
    clip = Record(SOURCE_CLIP_KEY)
    clip.set('DataDef', auid_value(datadef))
    clip.set('Length', u64(length))
    clip.set('StartTime', u64(start))
    clip.set_mobid('SourceID', source_mob_id)
    clip.set('SourceMobSlotID', u32(slot_id))
    return clip


def make_sequence(components, datadef, length=None):
    seq = Record(SEQUENCE_KEY)
    seq.set('DataDef', auid_value(datadef))
    if length is None:
        length = 0
        for comp in components:
            for tag, data in comp.fields:
                if tag == TAGS['Length']:
                    length += struct.unpack(">Q", data)[0]
    seq.set('Length', u64(length))
    seq.set_refs('Components', components)
    return seq


def make_track(slot_id, segment, edit_rate_num, edit_rate_den,
               physical=1, origin=0, key=TIMELINE_TRACK_KEY):
    track = Record(key)
    track.set('SlotID', u32(slot_id))
    track.set('PhysicalTrackNumber', u32(physical))
    track.set('EditRate', rational(edit_rate_num, edit_rate_den))
    track.set('Origin', s64(origin))
    track.set_ref('Segment', segment)
    return track


def make_network_locator(url):
    loc = Record(NETWORK_LOCATOR_KEY)
    loc.set('URLString', utf16be(url))
    return loc


def make_pcm_descriptor(sample_rate=48000, channels=2, bits=24,
                        locator=None):
    d = Record(PCM_DESCRIPTOR_KEY)
    d.set('ContainerFormat', auid_value(AUID(
        "0d010302-02010000-060e2b34-04010101")))
    d.set('SampleRate', rational(sample_rate, 1))
    d.set('AudioSamplingRate', rational(sample_rate, 1))
    d.set('Channels', u32(channels))
    d.set('QuantizationBits', u32(bits))
    block_align = channels * (bits // 8)
    d.set('BlockAlign', u16(block_align))
    d.set('AverageBPS', u32(sample_rate * block_align))
    d.set('DescriptorLength', s64(0))
    d.set('LinkedSlotID', u32(1))
    if locator:
        d.set_refs('Locator', [locator])
    return d


def make_cdci_descriptor(width=1920, height=1080, locator=None):
    d = Record(CDCI_DESCRIPTOR_KEY)
    d.set('ContainerFormat', auid_value(AUID(
        "0d010302-02010000-060e2b34-04010101")))
    d.set('SampleRate', rational(24, 1))
    d.set('ComponentWidth', u32(8))
    d.set('HorizontalSubsampling', u32(2))
    d.set('ImageAspectRatio', rational(16, 9))
    d.set('StoredWidth', u32(width))
    d.set('StoredHeight', u32(height))
    d.set('FrameLayout', u8(0))
    # video line map: count=2, size=4, two int32
    d.set('VideoLineMap',
          struct.pack(">II", 2, 4) + struct.pack(">ii", 0, 0))
    d.set('DescriptorLength', s64(0))
    d.set('LinkedSlotID', u32(1))
    if locator:
        d.set_refs('Locator', [locator])
    return d


def make_essence_data(mob_id):
    ed = Record(ESSENCE_DATA_KEY)
    ed.set_mobid('EssenceDataMobID', mob_id)
    return ed


def make_source_package(name, tracks, descriptor, mob_id=None):
    mob_id = mob_id or new_mob_id()
    pkg = Record(SOURCE_PACKAGE_KEY)
    pkg.set_mobid('MobID', mob_id)
    pkg.set('Name', utf16be(name))
    pkg.set_refs('Slots', tracks)
    pkg.set_ref('Descriptor', descriptor)
    return pkg, mob_id


def make_material_package(name, tracks, mob_id=None):
    mob_id = mob_id or new_mob_id()
    pkg = Record(MATERIAL_PACKAGE_KEY)
    pkg.set_mobid('MobID', mob_id)
    pkg.set('Name', utf16be(name))
    pkg.set_refs('Slots', tracks)
    return pkg, mob_id


def build_mxf(path, records, header_override=None):
    """
    Serialize records with a primer and header partition. records includes
    preface, content storage, packages and every object they reference.
    """
    data = serialize_mxf(records, header_override=header_override)
    with open(path, 'wb') as f:
        f.write(data)
    return path


def serialize_mxf(records, header_override=None):
    body = b""
    for record in records:
        body += record.klv()

    primer = primer_pack(records)
    header_value_len = len(primer) + len(body)
    header = (header_override(primer, body) if header_override
              else header_partition(header_value_len))
    return header + primer + body


def build_mxf_with_offsets(path, records):
    """
    Like build_mxf but also returns a mapping of instance id -> dict with
    the record's klv/value byte ranges so tests can mangle specific records.
    Offsets are computed while serializing, which avoids ambiguous class
    keys shared by several records.
    """
    body = b""
    offsets = {}
    for record in records:
        klv_start = len(body)
        record_klv = record.klv()
        # 16 byte key followed by the BER encoded value length
        ber = ber_encode(len(record.value()))
        value_start = klv_start + 16 + len(ber)
        value_end = value_start + len(record.value())
        offsets[record.instance_id] = {
            'klv_start': klv_start,
            'value_start': value_start,
            'value_end': value_end,
            'klv_end': value_end,
        }
        body += record_klv

    primer = primer_pack(records)
    header_value_len = len(primer) + len(body)
    header = header_partition(header_value_len)
    prefix_len = len(header) + len(primer)

    # shift to absolute file offsets
    for info in offsets.values():
        for key in ('klv_start', 'value_start', 'value_end', 'klv_end'):
            info[key] += prefix_len

    data = header + primer + body
    with open(path, 'wb') as f:
        f.write(data)
    return offsets


def find_tag_range(data, value_start, value_end, tag):
    """Return (size_field_offset, tag_data_start, tag_data_end) for a tag."""
    pos = value_start
    while pos < value_end:
        t = struct.unpack(">H", data[pos:pos + 2])[0]
        size = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        if t == tag:
            return pos + 2, pos + 4, pos + 4 + size
        pos += 4 + size
    raise KeyError("tag 0x%04x not found" % tag)


def set_tag_size(path, offsets, record, tag, new_size):
    """Rewrite a local tag's u16 size without moving any following bytes."""
    info = offsets[record.instance_id]
    with open(path, 'r+b') as f:
        data = f.read()
        size_off, _, _ = find_tag_range(
            data, info['value_start'], info['value_end'], tag)
        f.seek(size_off)
        f.write(struct.pack(">H", new_size))


def overwrite_bytes(path, offset, payload):
    with open(path, 'r+b') as f:
        f.seek(offset)
        f.write(payload)


def truncate_at(path, offset):
    with open(path, 'r+b') as f:
        f.truncate(offset)


def append_garbage(path, payload):
    with open(path, 'ab') as f:
        f.write(payload)



def make_preface(content_storage, op_pattern=OP_ATOM_UL):
    preface = Record(PREFACE_KEY)
    preface.set_ref('ContentStorage', content_storage)
    preface.set_auid('OperationalPattern', op_pattern)
    return preface


def make_content_storage(packages, essence_data=None):
    cs = Record(CONTENT_STORAGE_KEY)
    cs.set_refs('Packages', packages)
    if essence_data:
        cs.set_refs('EssenceContainerData', essence_data)
    return cs
