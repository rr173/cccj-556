from __future__ import (
    unicode_literals,
    absolute_import,
    print_function,
    division,
    )

import os
import random
import struct
import unittest

import aaf2
from aaf2.extract import (
    export_audio_tracks,
    AAFExtractError,
    SAMPLES_PER_FRAME,
    SAMPLES_PER_SECOND,
)
from aaf2.mobid import MobID

import common

FRAMES_PER_SECOND = 25
SPF = SAMPLES_PER_FRAME  # 1920 samples per frame
TAPE_SAMPLES = SAMPLES_PER_SECOND * 10

COMP_MOB_URN = ("urn:smpte:umid:060a2b34.01010105.01010f20.13000000."
                "11111111.22222222.33333333.44444444")


def make_pcm(n_samples, seed=1):
    r = random.Random(seed)
    return struct.pack('<%dh' % n_samples,
                       *[r.randint(-30000, 30000) for _ in range(n_samples)])


TAPE_PCM = make_pcm(TAPE_SAMPLES, seed=42)


def tape_values():
    return struct.unpack('<%dh' % TAPE_SAMPLES, TAPE_PCM)


# The fixture layout used by most tests:
#
# master slot (48000 Hz), length 76800:
#   [0, 48000)      -> tape [9600, 57600)
#   [48000, 52800)  -> filler
#   [52800, 76800)  -> tape [48000, 72000)
# composition track 1 (PhysicalTrackNumber 1), 65 frames:
#   frames [0,30)   -> master [0, 57600)
#   frames [30,40)  -> filler
#   frames [40,65)  -> master [24000, 72000)
# composition track 2 (PhysicalTrackNumber 2), 30 frames:
#   frames [0,30)   -> master [9600, 67200)

def master_sample(m):
    if 0 <= m < 48000:
        return 9600 + m
    if 48000 <= m < 52800:
        return None
    if 52800 <= m < 76800:
        return 48000 + (m - 52800)
    raise IndexError(m)


def track_master(track, frame):
    """master sample offset for the start of `frame` of `track`"""
    if track == 1:
        if 0 <= frame < 30:
            return frame * SPF
        if 30 <= frame < 40:
            return None
        if 40 <= frame < 65:
            return 24000 + (frame - 40) * SPF
    elif track == 2:
        if 0 <= frame < 30:
            return 9600 + frame * SPF
    raise IndexError((track, frame))


def expected_pcm(track, start_frame, end_frame, missing=frozenset()):
    tape = tape_values()
    out = []
    for f in range(start_frame, end_frame):
        m0 = track_master(track, f)
        for i in range(SPF):
            if m0 is None:
                out.append(0)
                continue
            t = master_sample(m0 + i)
            if t is None or t in missing:
                out.append(0)
            else:
                out.append(tape[t])
    return out


def expected_usages(tracks, start_frame, end_frame, missing):
    """brute-force per-sample missing usages, merged per the spec"""
    points = {}
    for track in tracks:
        p = 0
        for f in range(start_frame, end_frame):
            m0 = track_master(track, f)
            for i in range(SPF):
                if m0 is not None:
                    t = master_sample(m0 + i)
                    if t is not None and t in missing:
                        points.setdefault(t, set()).add((track, p))
                p += 1
    if not points:
        return []
    ranges = []
    for t in sorted(points):
        if ranges and t <= ranges[-1][1]:
            ranges[-1][1] = max(ranges[-1][1], t + 1)
        else:
            ranges.append([t, t + 1])
    entries = []
    for r0, r1 in ranges:
        usages = []
        by_track = {}
        for t in range(r0, r1):
            for (track, prod) in points.get(t, ()):
                by_track.setdefault(track, []).append((t, prod))
        for track in sorted(by_track):
            by_delta = {}
            for (t, prod) in by_track[track]:
                by_delta.setdefault(prod - t, []).append(t)
            for delta, ts in by_delta.items():
                ts.sort()
                s0 = ts[0]
                pe = ts[0] + 1
                for t in ts[1:]:
                    if t == pe:
                        pe = t + 1
                    else:
                        usages.append({'track': track,
                                       'source': (s0, pe),
                                       'product': (s0 + delta, pe + delta)})
                        s0 = t
                        pe = t + 1
                usages.append({'track': track,
                               'source': (s0, pe),
                               'product': (s0 + delta, pe + delta)})
        usages.sort(key=lambda u: (u['source'][0], u['track']))
        entries.append({'range': (r0, r1), 'usages': usages})
    return entries


def norm_report(report):
    out = []
    for e in report:
        out.append({'range': tuple(e['range']),
                    'usages': [{'track': u['track'],
                                'source': tuple(u['source']),
                                'product': tuple(u['product'])}
                               for u in e['usages']]})
    out.sort(key=lambda e: e['range'][0])
    return out


def build_fixture(path, essence_last=True):
    with aaf2.open(path, 'w') as f:
        tape = f.create.SourceMob()
        tape.name = "TAPE"
        f.content.mobs.append(tape)
        ess, slot = tape.create_essence(edit_rate=SAMPLES_PER_SECOND,
                                        media_kind='sound')
        desc = f.create.PCMDescriptor()
        tape.descriptor = desc
        desc['Channels'].value = 1
        desc['BlockAlign'].value = 2
        desc['SampleRate'].value = SAMPLES_PER_SECOND
        desc['AverageBPS'].value = SAMPLES_PER_SECOND * 2
        desc['QuantizationBits'].value = 16
        desc['AudioSamplingRate'].value = SAMPLES_PER_SECOND
        desc.length = TAPE_SAMPLES
        slot.segment.length = TAPE_SAMPLES
        ess.open('w').write(b'\0\0' if essence_last else TAPE_PCM)
        tape_mob_id = tape.mob_id

        master = f.create.MasterMob()
        master.name = "MASTER"
        f.content.mobs.append(master)
        mslot = master.create_empty_sequence_slot(edit_rate=SAMPLES_PER_SECOND,
                                                  media_kind='sound')
        mslot.segment.components.append(
            tape.create_source_clip(slot_id=1, start=9600, length=48000,
                                    media_kind='sound'))
        mslot.segment.components.append(f.create.Filler('sound', 4800))
        mslot.segment.components.append(
            tape.create_source_clip(slot_id=1, start=48000, length=24000,
                                    media_kind='sound'))

        comp = f.create.CompositionMob()
        comp.name = "COMP"
        comp.mob_id = MobID(COMP_MOB_URN)
        f.content.mobs.append(comp)
        s1 = comp.create_empty_sequence_slot(edit_rate=FRAMES_PER_SECOND,
                                             media_kind='sound')
        s1['PhysicalTrackNumber'].value = 1
        s1.segment.components.append(
            master.create_source_clip(slot_id=mslot.slot_id, start=0,
                                      length=30, media_kind='sound'))
        s1.segment.components.append(f.create.Filler('sound', 10))
        s1.segment.components.append(
            master.create_source_clip(slot_id=mslot.slot_id, start=24000,
                                      length=25, media_kind='sound'))
        s2 = comp.create_empty_sequence_slot(edit_rate=FRAMES_PER_SECOND,
                                             media_kind='sound')
        s2['PhysicalTrackNumber'].value = 2
        s2.segment.components.append(
            master.create_source_clip(slot_id=mslot.slot_id, start=9600,
                                      length=30, media_kind='sound'))

    if essence_last:
        # second session: the real essence lands in fresh sectors at the
        # end of the file, so a tail truncation only removes essence
        with aaf2.open(path, 'rw') as f:
            next(f.content.sourcemobs()).essence.open('w').write(TAPE_PCM)
    return tape_mob_id


def essence_layout(path):
    with aaf2.open(path, 'r') as f:
        s = next(f.content.sourcemobs()).essence.open('r')
        return list(s.fat_chain), f.cfb.sector_size


def missing_samples(chain, sector_size, file_size, lo=0, hi=TAPE_SAMPLES):
    """tape samples in [lo, hi) whose bytes lie outside `file_size`"""
    missing = set()
    for smp in range(lo, hi):
        byte = smp * 2
        sid = chain[byte // sector_size]
        if (sid + 1) * sector_size + (byte % sector_size) + 2 > file_size:
            missing.add(smp)
    return missing


def truncate(path, out_path, keep_bytes):
    data = open(path, 'rb').read()
    open(out_path, 'wb').write(data[:keep_bytes])


def read_exported_pcm(path, track_no):
    with aaf2.open(path, 'r') as f:
        for mob in f.content.sourcemobs():
            if mob.name == "Track %d.PHYS" % track_no:
                data = mob.essence.open('r').read()
                return list(struct.unpack('<%dh' % (len(data) // 2), data))
    raise KeyError(track_no)


def exported_slots(path):
    with aaf2.open(path, 'r') as f:
        comp = next(f.content.compositionmobs())
        result = []
        for slot in comp.slots:
            ptn = None
            if 'PhysicalTrackNumber' in slot:
                ptn = slot['PhysicalTrackNumber'].value
            result.append((slot.slot_id, ptn, int(slot.edit_rate),
                           slot.length))
        return result


class ExtractTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.src = common.get_test_file('extract_basic.aaf')
        build_fixture(cls.src)
        cls.chain, cls.sector_size = essence_layout(cls.src)
        cls.file_size = os.path.getsize(cls.src)

    def out_path(self, name):
        path = common.get_test_file(name)
        if os.path.exists(path):
            os.remove(path)
        return path

    def test_basic_export(self):
        out = self.out_path('extract_out_basic.aaf')
        report = export_audio_tracks(self.src, COMP_MOB_URN, [1, 2], 5, 30,
                                     out)
        self.assertEqual(report, [])
        slots = exported_slots(out)
        # track numbers and relative order preserved, 25 fps, 25 frames
        self.assertEqual([s[1] for s in slots], [1, 2])
        self.assertTrue(all(s[2] == 25 and s[3] == 25 for s in slots))
        self.assertEqual(read_exported_pcm(out, 1), expected_pcm(1, 5, 30))
        self.assertEqual(read_exported_pcm(out, 2), expected_pcm(2, 5, 30))

    def test_track_order_preserved(self):
        out = self.out_path('extract_out_order.aaf')
        report = export_audio_tracks(self.src, COMP_MOB_URN, [2, 1], 0, 30,
                                     out)
        self.assertEqual(report, [])
        self.assertEqual([s[1] for s in exported_slots(out)], [2, 1])

    def test_full_track_range(self):
        out = self.out_path('extract_out_full.aaf')
        report = export_audio_tracks(self.src, COMP_MOB_URN, 1, 0, 65, out)
        self.assertEqual(report, [])
        self.assertEqual(read_exported_pcm(out, 1), expected_pcm(1, 0, 65))
        self.assertEqual(exported_slots(out)[0][3], 65)

    def test_truncated_tail(self):
        # cut so physical sectors from chain sector index 190 on are gone
        cut_sid = self.chain[190]
        cut = (cut_sid + 1) * self.sector_size
        damaged = common.get_test_file('extract_trunc.aaf')
        truncate(self.src, damaged, cut)
        missing = missing_samples(self.chain, self.sector_size, cut)
        self.assertTrue(missing)

        out = self.out_path('extract_out_trunc.aaf')
        report = export_audio_tracks(damaged, COMP_MOB_URN, [1, 2], 5, 30,
                                     out)
        self.assertEqual(read_exported_pcm(out, 1),
                         expected_pcm(1, 5, 30, missing))
        self.assertEqual(read_exported_pcm(out, 2),
                         expected_pcm(2, 5, 30, missing))
        self.assertEqual(norm_report(report),
                         expected_usages([1, 2], 5, 30, missing))
        # every reported sample is really missing and really used
        for entry in report:
            self.assertEqual(entry['slot_id'], 1)
            for usage in entry['usages']:
                for t in range(*usage['source']):
                    self.assertIn(t, missing)

    def test_truncated_mid_sample(self):
        # cut at an odd byte: the straddling sample must count as missing
        cut_sid = self.chain[190]
        cut = (cut_sid + 1) * self.sector_size + 1
        damaged = common.get_test_file('extract_trunc_odd.aaf')
        truncate(self.src, damaged, cut)
        missing = missing_samples(self.chain, self.sector_size, cut)
        # stream bytes [0, 190*sector_size + 1) are present, so the sample
        # straddling stream byte 190*sector_size is not fully readable
        boundary = (190 * self.sector_size + 1) // 2
        self.assertIn(boundary, missing)
        self.assertNotIn(boundary - 1, missing)

        out = self.out_path('extract_out_trunc_odd.aaf')
        report = export_audio_tracks(damaged, COMP_MOB_URN, [1, 2], 5, 30,
                                     out)
        self.assertEqual(read_exported_pcm(out, 1),
                         expected_pcm(1, 5, 30, missing))
        self.assertEqual(norm_report(report),
                         expected_usages([1, 2], 5, 30, missing))

    def test_reversed_chain(self):
        # rewrite the essence in place: pyaaf2 reuses freed sectors in
        # reverse order, so later logical sectors sit physically earlier
        rev = common.get_test_file('extract_reversed.aaf')
        with open(self.src, 'rb') as f:
            data = f.read()
        with open(rev, 'wb') as f:
            f.write(data)
        with aaf2.open(rev, 'rw') as f:
            next(f.content.sourcemobs()).essence.open('w').write(TAPE_PCM)
        chain, sector_size = essence_layout(rev)
        self.assertEqual(chain[0], max(chain))  # really reversed

        # truncate: physically early sectors survive, physically late gone;
        # those are the *logically later* ones
        keep_sid = sorted(chain)[len(chain) // 2]
        cut = (keep_sid + 1) * sector_size
        damaged = common.get_test_file('extract_reversed_trunc.aaf')
        truncate(rev, damaged, cut)
        missing = missing_samples(chain, sector_size, cut)
        self.assertTrue(missing)
        self.assertTrue(max(missing) < TAPE_SAMPLES - 1 or len(missing) < TAPE_SAMPLES // 2)

        out = self.out_path('extract_out_reversed.aaf')
        report = export_audio_tracks(damaged, COMP_MOB_URN, [1, 2], 5, 30,
                                     out)
        self.assertEqual(read_exported_pcm(out, 1),
                         expected_pcm(1, 5, 30, missing))
        self.assertEqual(norm_report(report),
                         expected_usages([1, 2], 5, 30, missing))

    def test_unused_missing_bytes_ignored(self):
        # damage far outside the selection must not matter
        cut_sid = self.chain[190]
        cut = (cut_sid + 1) * self.sector_size
        damaged = common.get_test_file('extract_trunc2.aaf')
        truncate(self.src, damaged, cut)
        out = self.out_path('extract_out_unused.aaf')
        report = export_audio_tracks(damaged, COMP_MOB_URN, [2], 5, 10, out)
        self.assertEqual(report, [])
        self.assertEqual(read_exported_pcm(out, 2), expected_pcm(2, 5, 10))

    def test_bad_magic(self):
        bad = common.get_test_file('extract_bad_magic.aaf')
        with open(bad, 'wb') as f:
            f.write(b'\xde\xad\xbe\xef' * 256)
        out = self.out_path('extract_out_bad.aaf')
        self.assertRaises(AAFExtractError, export_audio_tracks,
                          bad, COMP_MOB_URN, [1], 0, 10, out)
        self.assertFalse(os.path.exists(out))

    def test_reference_cycle(self):
        cyc = common.get_test_file('extract_cycle.aaf')
        with aaf2.open(cyc, 'w') as f:
            master_a = f.create.MasterMob()
            master_b = f.create.MasterMob()
            f.content.mobs.append(master_a)
            f.content.mobs.append(master_b)
            slot_a = master_a.create_empty_sequence_slot(
                edit_rate=SAMPLES_PER_SECOND, media_kind='sound')
            slot_b = master_b.create_empty_sequence_slot(
                edit_rate=SAMPLES_PER_SECOND, media_kind='sound')
            clip = f.create.SourceClip(media_kind='sound')
            clip.mob = master_b
            clip.slot = slot_b
            clip.start = 0
            clip.length = 48000
            slot_a.segment.components.append(clip)
            clip = f.create.SourceClip(media_kind='sound')
            clip.mob = master_a
            clip.slot = slot_a
            clip.start = 0
            clip.length = 48000
            slot_b.segment.components.append(clip)
            comp = f.create.CompositionMob()
            comp.mob_id = MobID(COMP_MOB_URN)
            f.content.mobs.append(comp)
            s1 = comp.create_empty_sequence_slot(edit_rate=FRAMES_PER_SECOND,
                                                 media_kind='sound')
            s1['PhysicalTrackNumber'].value = 1
            s1.segment.components.append(
                master_a.create_source_clip(slot_id=slot_a.slot_id, start=0,
                                            length=10, media_kind='sound'))
        out = self.out_path('extract_out_cycle.aaf')
        with self.assertRaises(AAFExtractError) as cm:
            export_audio_tracks(cyc, COMP_MOB_URN, [1], 0, 5, out)
        self.assertIn('cycle', str(cm.exception))
        self.assertFalse(os.path.exists(out))

    def test_clip_out_of_range(self):
        oor = common.get_test_file('extract_oor.aaf')
        with aaf2.open(oor, 'w') as f:
            tape = f.create.SourceMob()
            tape.name = "TAPE"
            f.content.mobs.append(tape)
            ess, slot = tape.create_essence(edit_rate=SAMPLES_PER_SECOND,
                                            media_kind='sound')
            desc = f.create.PCMDescriptor()
            tape.descriptor = desc
            desc['Channels'].value = 1
            desc['BlockAlign'].value = 2
            desc['SampleRate'].value = SAMPLES_PER_SECOND
            desc['AverageBPS'].value = SAMPLES_PER_SECOND * 2
            desc['QuantizationBits'].value = 16
            desc['AudioSamplingRate'].value = SAMPLES_PER_SECOND
            desc.length = TAPE_SAMPLES
            slot.segment.length = TAPE_SAMPLES
            ess.open('w').write(TAPE_PCM)

            master = f.create.MasterMob()
            f.content.mobs.append(master)
            mslot = master.create_empty_sequence_slot(
                edit_rate=SAMPLES_PER_SECOND, media_kind='sound')
            mslot.segment.components.append(
                tape.create_source_clip(slot_id=1, start=0, length=48000,
                                        media_kind='sound'))
            comp = f.create.CompositionMob()
            comp.mob_id = MobID(COMP_MOB_URN)
            f.content.mobs.append(comp)
            s1 = comp.create_empty_sequence_slot(edit_rate=FRAMES_PER_SECOND,
                                                 media_kind='sound')
            s1['PhysicalTrackNumber'].value = 1
            # 30 frames over a 25-frame master slot
            s1.segment.components.append(
                master.create_source_clip(slot_id=mslot.slot_id, start=0,
                                          length=30, media_kind='sound'))
        out = self.out_path('extract_out_oor.aaf')
        with self.assertRaises(AAFExtractError) as cm:
            export_audio_tracks(oor, COMP_MOB_URN, [1], 0, 30, out)
        self.assertIn('out of range', str(cm.exception))
        self.assertFalse(os.path.exists(out))
        # but the in-range part of the same clip is fine
        out2 = self.out_path('extract_out_oor_ok.aaf')
        report = export_audio_tracks(oor, COMP_MOB_URN, [1], 0, 25, out2)
        self.assertEqual(report, [])

    def test_broken_allocation(self):
        # cut the essence FAT chain short: allocation can no longer
        # locate the tape
        damaged = common.get_test_file('extract_broken_alloc.aaf')
        with open(self.src, 'rb') as f:
            data = bytearray(f.read())
        with aaf2.open(self.src, 'r') as f:
            fat_sid = [sid for t, i, sid in f.cfb.iter_difat()
                       if sid < 0xFFFFFFFA][0]
        fat_offset = (fat_sid + 1) * self.sector_size
        # end the chain at the sector that holds tape sample ~40000
        cut_index = (40000 * 2) // self.sector_size
        sid = self.chain[cut_index]
        struct.pack_into('<I', data, fat_offset + 4 * sid, 0xFFFFFFFE)
        with open(damaged, 'wb') as f:
            f.write(data)
        out = self.out_path('extract_out_broken.aaf')
        self.assertRaises(AAFExtractError, export_audio_tracks,
                          damaged, COMP_MOB_URN, [1, 2], 5, 30, out)
        self.assertFalse(os.path.exists(out))

    def test_target_preserved_on_failure(self):
        out = self.out_path('extract_out_preserved.aaf')
        with open(out, 'wb') as f:
            f.write(b'ORIGINAL CONTENT')
        bad = common.get_test_file('extract_bad_magic.aaf')
        self.assertRaises(AAFExtractError, export_audio_tracks,
                          bad, COMP_MOB_URN, [1], 0, 10, out)
        with open(out, 'rb') as f:
            self.assertEqual(f.read(), b'ORIGINAL CONTENT')
        # no temp files left behind
        leftovers = [n for n in os.listdir(common.sandbox())
                     if n.startswith('.aaf-extract-')]
        self.assertEqual(leftovers, [])

    def test_source_untouched_and_reusable_process(self):
        import hashlib
        before = hashlib.sha256(open(self.src, 'rb').read()).hexdigest()
        bad = common.get_test_file('extract_bad_magic.aaf')
        out = self.out_path('extract_out_next.aaf')
        self.assertRaises(AAFExtractError, export_audio_tracks,
                          bad, COMP_MOB_URN, [1], 0, 10, out)
        # the same process can still handle a good file afterwards
        report = export_audio_tracks(self.src, COMP_MOB_URN, [1, 2], 5, 30,
                                     out)
        self.assertEqual(report, [])
        after = hashlib.sha256(open(self.src, 'rb').read()).hexdigest()
        self.assertEqual(before, after)

    def test_target_must_differ_from_source(self):
        self.assertRaises(AAFExtractError, export_audio_tracks,
                          self.src, COMP_MOB_URN, [1], 0, 10, self.src)

    def test_unknown_mob_and_track(self):
        out = self.out_path('extract_out_unknown.aaf')
        self.assertRaises(AAFExtractError, export_audio_tracks,
                          self.src,
                          "urn:smpte:umid:060a2b34.01010105.01010f20."
                          "13000000.99999999.99999999.99999999.99999999",
                          [1], 0, 10, out)
        self.assertRaises(AAFExtractError, export_audio_tracks,
                          self.src, COMP_MOB_URN, [99], 0, 10, out)
        self.assertFalse(os.path.exists(out))

    def test_selection_must_be_within_tracks(self):
        out = self.out_path('extract_out_sel.aaf')
        # track 2 is only 30 frames long
        self.assertRaises(AAFExtractError, export_audio_tracks,
                          self.src, COMP_MOB_URN, [1, 2], 0, 31, out)
        self.assertFalse(os.path.exists(out))


if __name__ == '__main__':
    unittest.main()
