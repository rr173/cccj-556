"""
Tests for selective, package based OP-Atom MXF linking with damage
tolerance. These fixtures are built by hand in pure Python so no ffmpeg or
real media files are needed.
"""
from __future__ import (
    unicode_literals,
    absolute_import,
    print_function,
    division,
    )

import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'mxf_fixtures'))

import mxf_builder as B  # noqa: E402
from mxf_fixtures import scenarios  # noqa: E402

import aaf2  # noqa: E402
from aaf2 import mxf, mobid, mobs, components, mobslots, essence  # noqa: E402
from aaf2.exceptions import MXFLinkError  # noqa: E402


RESULTS = os.path.join(os.path.dirname(__file__), 'results', 'selective_mxf')


class SelectiveMXFTestBase(unittest.TestCase):

    def setUp(self):
        # start from a clean, suite specific output directory so reruns and
        # the "target must not exist" behaviour never see stale files
        if os.path.isdir(RESULTS):
            shutil.rmtree(RESULTS)
        os.makedirs(RESULTS)
        self.tmp = RESULTS
        self._counter = 0

    def path(self, name):
        self._counter += 1
        return os.path.join(self.tmp, "%02d_%s" % (self._counter, name))

    def new_scenario(self):
        return scenarios.Scenario()


class HappyPathTests(SelectiveMXFTestBase):

    def test_select_only_requested_packages(self):
        s = self.new_scenario()
        vid = s.good_video()
        aud = s.good_audio()
        tc = s.good_with_filler_timecode()
        path = self.path('select.mxf')
        s.write(path)

        out = self.path('select.aaf')
        report = aaf2.link_mxf_packages(path, [vid], out)

        self.assertEqual(report.success, [vid])
        self.assertEqual(report.failed, [])
        self.assertTrue(os.path.exists(out))

        with aaf2.open(out, 'r') as f:
            ids = {mob.mob_id for mob in f.content.mobs}
            # requested material + its source only
            self.assertEqual(ids, {vid, s.pic_src_id})
            self.assertNotIn(aud, ids)
            self.assertNotIn(s.snd_src_id, ids)
            self.assertNotIn(tc, ids)

    def test_reopen_finds_mobs_by_original_mob_id(self):
        s = self.new_scenario()
        vid = s.good_video()
        path = self.path('reopen.mxf')
        s.write(path)
        out = self.path('reopen.aaf')
        aaf2.link_mxf_packages(path, [vid], out)

        with aaf2.open(out, 'r') as f:
            master = f.content.mobs.get(vid)
            source = f.content.mobs.get(s.pic_src_id)
            self.assertIsInstance(master, mobs.MasterMob)
            self.assertIsInstance(source, mobs.SourceMob)

            # track numbering, edit rate, clip start/length preserved
            slot = master.slot_at(1)
            self.assertIsInstance(slot, mobslots.TimelineMobSlot)
            self.assertEqual(slot.edit_rate.numerator, 24)
            self.assertEqual(slot.edit_rate.denominator, 1)
            seq = slot.segment
            self.assertIsInstance(seq, components.Sequence)
            clip = seq.components[0]
            self.assertIsInstance(clip, components.SourceClip)
            self.assertEqual(clip.length, 240)
            self.assertEqual(clip.start, 0)
            self.assertEqual(clip.slot_id, 1)
            self.assertEqual(clip.mob_id, s.pic_src_id)
            # source package/source slot relationship
            self.assertIs(clip.mob, source)
            self.assertIs(clip.slot, source.slot_at(1))

            # original MXF locatable through the descriptor
            descriptor = source.descriptor
            self.assertIsInstance(descriptor, essence.CDCIDescriptor)
            urls = [loc['URLString'].value
                    for loc in descriptor['Locator'].value]
            self.assertIn('file://' + path, urls)

    def test_audio_descriptor_and_rates_preserved(self):
        s = self.new_scenario()
        aud = s.good_audio()
        path = self.path('audio.mxf')
        s.write(path)
        out = self.path('audio.aaf')
        aaf2.link_mxf_packages(path, [aud], out)

        with aaf2.open(out, 'r') as f:
            master = f.content.mobs.get(aud)
            source = f.content.mobs.get(s.snd_src_id)
            rate = master.slot_at(1).edit_rate
            self.assertEqual((rate.numerator, rate.denominator),
                             (48000, 1))
            clip = master.slot_at(1).segment.components[0]
            self.assertEqual(clip.start, 0)
            self.assertEqual(clip.length, 48000)
            self.assertEqual(clip.slot_id, 1)
            self.assertIsInstance(source.descriptor,
                                  essence.PCMDescriptor)
            self.assertEqual(source.descriptor['Channels'].value, 2)

    def test_filler_and_timecode_components(self):
        s = self.new_scenario()
        tc = s.good_with_filler_timecode()
        path = self.path('tc.mxf')
        s.write(path)
        out = self.path('tc.aaf')
        aaf2.link_mxf_packages(path, [tc], out)

        with aaf2.open(out, 'r') as f:
            master = f.content.mobs.get(tc)
            comps = master.slot_at(1).segment.components
            types = [type(c) for c in comps]
            self.assertEqual(
                types,
                [components.SourceClip, components.Filler,
                 components.Timecode])
            timecode = comps[2]
            self.assertEqual(timecode['FPS'].value, 24)
            self.assertEqual(timecode.start, 0)
            self.assertEqual(timecode.length, 100)

    def test_shared_source_package_appears_once(self):
        s = self.new_scenario()
        first = s.add_material(
            'SHARED_1', s.pic_src_id, 1, 0, 100,
            B.DATADEF_PICTURE, 24, 1)
        second = s.add_material(
            'SHARED_2', s.pic_src_id, 1, 50, 140,
            B.DATADEF_PICTURE, 24, 1)
        path = self.path('shared.mxf')
        s.write(path)
        out = self.path('shared.aaf')
        report = aaf2.link_mxf_packages(path, [first, second], out)

        self.assertEqual(sorted(report.success), sorted([first, second]))
        with aaf2.open(out, 'r') as f:
            source_mobs = [m for m in f.content.mobs
                           if m.mob_id == s.pic_src_id]
            self.assertEqual(len(source_mobs), 1)
            # no media bytes: only mobs, no essence data objects
            self.assertEqual(len(f.content.essencedata), 0)

    def test_mob_id_accepted_as_string(self):
        s = self.new_scenario()
        vid = s.good_video()
        path = self.path('string_id.mxf')
        s.write(path)
        out = self.path('string_id.aaf')
        report = aaf2.link_mxf_packages(path, [str(vid)], out)
        self.assertEqual(report.success, [vid])

    def test_target_must_not_exist(self):
        s = self.new_scenario()
        vid = s.good_video()
        path = self.path('exists.mxf')
        s.write(path)
        out = self.path('exists.aaf')
        aaf2.link_mxf_packages(path, [vid], out)
        with self.assertRaises(IOError):
            aaf2.link_mxf_packages(path, [vid], out)

    def test_empty_request_rejected(self):
        s = self.new_scenario()
        path = self.path('empty.mxf')
        s.write(path)
        with self.assertRaises(ValueError):
            aaf2.link_mxf_packages(path, [], self.path('empty.aaf'))

    def test_non_opatom_rejected(self):
        s = self.new_scenario()
        vid = s.good_video()
        path = self.path('op1a.mxf')
        # force an OP1a operational pattern via a preface override style:
        # easiest is to write then patch the header pattern AUID
        s.write(path)
        op1a = B.AUID("060e2b34-04010101-0d010201-01010000")
        with open(path, 'r+b') as f:
            data = f.read()
            needle = bytes(B.OP_ATOM_UL.bytes_be)
            pos = data.find(needle)
            f.seek(pos)
            f.write(bytes(op1a.bytes_be))
        out = self.path('op1a.aaf')
        report = aaf2.link_mxf_packages(path, [vid], out)
        self.assertEqual(report.results[vid].reason,
                         MXFLinkError.NOT_OPATOM)
        self.assertFalse(os.path.exists(out))


class DamageTests(SelectiveMXFTestBase):

    def test_missing_reference_rejected(self):
        # material clip points at a source package that does not exist
        s = self.new_scenario()
        ghost = mobid.MobID.new()
        bad = s.add_material(
            'BAD_MISSING', ghost, 1, 0, 100,
            B.DATADEF_PICTURE, 24, 1)
        good = s.good_video()
        path = self.path('missing_ref.mxf')
        offsets = s.write(path)

        out = self.path('missing_ref.aaf')
        report = aaf2.link_mxf_packages(path, [bad, good], out)

        self.assertEqual(report.success, [good])
        failure = report.results[bad]
        self.assertEqual(failure.reason, MXFLinkError.MISSING_REFERENCE)
        self.assertIsNotNone(failure.offset)
        with aaf2.open(out, 'r') as f:
            ids = {m.mob_id for m in f.content.mobs}
            self.assertNotIn(bad, ids)
            self.assertIn(good, ids)

    def test_package_not_found(self):
        s = self.new_scenario()
        s.good_video()
        path = self.path('not_found.mxf')
        s.write(path)
        unknown = mobid.MobID.new()
        out = self.path('not_found.aaf')
        report = aaf2.link_mxf_packages(path, [unknown], out)
        self.assertEqual(report.success, [])
        self.assertEqual(report.results[unknown].reason,
                         MXFLinkError.PACKAGE_NOT_FOUND)
        self.assertFalse(os.path.exists(out))

    def test_all_failures_create_no_target(self):
        s = self.new_scenario()
        ghost = mobid.MobID.new()
        bad = s.add_material(
            'BAD', ghost, 1, 0, 100,
            B.DATADEF_PICTURE, 24, 1)
        path = self.path('all_fail.mxf')
        s.write(path)
        out = self.path('all_fail.aaf')
        report = aaf2.link_mxf_packages(path, [bad], out)
        self.assertEqual(report.success, [])
        self.assertEqual(len(report.failed), 1)
        self.assertFalse(os.path.exists(out))

    def test_duplicate_package_identity_rejected(self):
        s = self.new_scenario()
        vid = s.good_video()
        # build a second, distinct package record that claims the same MobID
        # but has its own instance id and a different name
        original = s.material['GOOD_VIDEO']['package']
        clone = B.Record(B.MATERIAL_PACKAGE_KEY)
        clone.set_mobid('MobID', vid)
        clone.set('Name', B.utf16be('GOOD_VIDEO_DUP'))
        clone.set_refs('Slots', s.material['GOOD_VIDEO']['tracks'])

        path = self.path('duplicate.mxf')
        ed_pic = B.make_essence_data(s.pic_src_id)
        packages = [m['package'] for m in s.material.values()]
        packages += [s.pic_src, clone]
        cs = B.make_content_storage(packages, [ed_pic])
        preface = B.make_preface(cs)
        records = [preface, cs] + s.records(extra=[ed_pic, clone])
        B.build_mxf(path, records)

        # the parser now indexes both records under the same MobID
        m = mxf.MXFFile(path)
        self.assertEqual(len(m.find_packages(vid)), 2)

        out = self.path('duplicate.aaf')
        report = aaf2.link_mxf_packages(path, [vid], out)
        self.assertEqual(report.results[vid].reason,
                         MXFLinkError.DUPLICATE_PACKAGE)
        self.assertFalse(os.path.exists(out))

    def test_private_track_damage_does_not_block_other_package(self):
        # Two materials reference the same picture source track. Damage only
        # the first material's own track record; the second must still link.
        s = self.new_scenario()
        first = s.add_material(
            'PRIVATE_BAD', s.pic_src_id, 1, 0, 100,
            B.DATADEF_PICTURE, 24, 1)
        second = s.add_material(
            'PRIVATE_GOOD', s.pic_src_id, 1, 0, 100,
            B.DATADEF_PICTURE, 24, 1)
        path = self.path('private_damage.mxf')
        offsets = s.write(path)

        # corrupt the EditRate field of the first material's track so its
        # record keeps a parse error without touching the shared source
        bad_track = s.material['PRIVATE_BAD']['tracks'][0]
        B.set_tag_size(path, offsets, bad_track, B.TAGS['EditRate'], 3)

        out = self.path('private_damage.aaf')
        report = aaf2.link_mxf_packages(path, [first, second], out)
        self.assertEqual(report.success, [second])
        failure = report.results[first]
        self.assertEqual(failure.reason, MXFLinkError.CORRUPT_RECORD)
        self.assertIsNotNone(failure.offset)

        with aaf2.open(out, 'r') as f:
            ids = {m.mob_id for m in f.content.mobs}
            self.assertIn(second, ids)
            self.assertIn(s.pic_src_id, ids)
            self.assertNotIn(first, ids)

    def test_shared_source_damage_rejects_both_packages(self):
        # Damage the shared source package's own track: every material
        # depending on it must be rejected.
        s = self.new_scenario()
        first = s.add_material(
            'S1', s.pic_src_id, 1, 0, 100,
            B.DATADEF_PICTURE, 24, 1)
        second = s.add_material(
            'S2', s.pic_src_id, 1, 0, 100,
            B.DATADEF_PICTURE, 24, 1)
        path = self.path('shared_damage.mxf')
        offsets = s.write(path)

        B.set_tag_size(path, offsets, s.pic_track,
                       B.TAGS['EditRate'], 3)

        out = self.path('shared_damage.aaf')
        report = aaf2.link_mxf_packages(path, [first, second], out)
        self.assertEqual(report.success, [])
        reasons = {report.results[i].reason for i in (first, second)}
        self.assertEqual(reasons, {MXFLinkError.CORRUPT_RECORD})
        self.assertFalse(os.path.exists(out))

    def test_field_overrun_keeps_following_records(self):
        # A tag whose size overruns its own record. The following records are
        # still parsed because KLV boundaries delimit records.
        s = self.new_scenario()
        vid = s.good_video()
        aud = s.good_audio()
        path = self.path('overrun.mxf')
        offsets = s.write(path)

        # blow up the video descriptor's last tag size
        B.set_tag_size(path, offsets, s.pic_desc,
                       B.TAGS['LinkedSlotID'], 200)

        m = mxf.MXFFile(path)
        # the audio package, fully after the damaged record, must still parse
        self.assertEqual(len(m.find_packages(aud)), 1)

        out = self.path('overrun.aaf')
        report = aaf2.link_mxf_packages(path, [vid, aud], out)
        self.assertEqual(report.success, [aud])
        self.assertIn(report.results[vid].reason,
                      (MXFLinkError.CORRUPT_RECORD,
                       MXFLinkError.TRUNCATED_HEADER))
        # the rejection carries a locatable offset
        self.assertIsNotNone(report.results[vid].offset)

    def test_truncated_header_rejects_but_does_not_crash(self):
        s = self.new_scenario()
        vid = s.good_video()
        aud = s.good_audio()
        path = self.path('trunc.mxf')
        offsets = s.write(path)

        # cut the file in the middle of the video material package record.
        # The audio package is emitted after it, so arrange audio before the
        # cut by writing a dedicated scenario.
        s2 = self.new_scenario()
        aud2 = s2.good_audio()
        vid2 = s2.good_video()
        path = self.path('trunc2.mxf')
        offsets = s2.write(path)
        video_pkg = s2.material['GOOD_VIDEO']['package']
        cut = offsets[video_pkg.instance_id]['value_start'] + 5
        B.truncate_at(path, cut)

        m = mxf.MXFFile(path)
        self.assertTrue(any(
            e.reason == MXFLinkError.TRUNCATED_HEADER
            for e in m.parse_errors))

        out = self.path('trunc.aaf')
        report = aaf2.link_mxf_packages(path, [vid2, aud2], out)
        # the audio package and its source are complete and before the cut,
        # so it still links; the cut video package is rejected
        self.assertEqual(report.success, [aud2])
        self.assertEqual(len(report.failed), 1)
        failure = report.results[vid2]
        self.assertIn(failure.reason,
                      (MXFLinkError.TRUNCATED_HEADER,
                       MXFLinkError.PACKAGE_NOT_FOUND,
                       MXFLinkError.CORRUPT_RECORD))
        self.assertTrue(os.path.exists(out))

    def test_unsupported_descriptor_rejected(self):
        s = self.new_scenario()
        vid = s.good_video()
        path = self.path('bad_desc.mxf')
        offsets = s.write(path)

        # turn the CDCI descriptor's class key into an unknown descriptor
        info = offsets[s.pic_desc.instance_id]
        B.overwrite_bytes(
            path, info['klv_start'],
            bytes(B.AUID("060e2b34-0253-0101-0d01-010101017f00").bytes_be))
        out = self.path('bad_desc.aaf')
        report = aaf2.link_mxf_packages(path, [vid], out)
        self.assertEqual(report.results[vid].reason,
                         MXFLinkError.MISSING_REFERENCE)
        self.assertFalse(os.path.exists(out))

    def test_input_file_never_modified(self):
        s = self.new_scenario()
        vid = s.good_video()
        path = self.path('readonly.mxf')
        s.write(path)
        with open(path, 'rb') as f:
            before = f.read()

        ghost = mobid.MobID.new()
        out = self.path('readonly.aaf')
        aaf2.link_mxf_packages(path, [vid, ghost], out)

        with open(path, 'rb') as f:
            after = f.read()
        self.assertEqual(before, after)

    def test_unsupported_component_rejected(self):
        s = self.new_scenario()
        pulldown = B.Record(
            B.AUID("060e2b34-0253-0101-0d01-010101010c00"))
        pulldown.set('DataDef', B.auid_value(B.DATADEF_PICTURE))
        pulldown.set('Length', B.u64(100))
        bad = s.add_material(
            'PULLDOWN_BAD', s.pic_src_id, 1, 0, 100,
            B.DATADEF_PICTURE, 24, 1, components=[pulldown])
        path = self.path('unsupported.mxf')
        s.write(path)
        out = self.path('unsupported.aaf')
        report = aaf2.link_mxf_packages(path, [bad], out)
        failure = report.results[bad]
        self.assertEqual(failure.reason,
                         MXFLinkError.UNSUPPORTED_COMPONENT)
        self.assertIsNotNone(failure.offset)
        self.assertFalse(os.path.exists(out))

    def test_source_slot_id_mismatch_rejected(self):
        s = self.new_scenario()
        # source package only has slot 1; ask for slot 9
        bad = s.add_material(
            'SLOT_MISMATCH', s.pic_src_id, 9, 0, 100,
            B.DATADEF_PICTURE, 24, 1)
        good = s.good_video()
        path = self.path('slot_mismatch.mxf')
        s.write(path)
        out = self.path('slot_mismatch.aaf')
        report = aaf2.link_mxf_packages(path, [bad, good], out)
        self.assertEqual(report.success, [good])
        self.assertEqual(report.results[bad].reason,
                         MXFLinkError.MISSING_REFERENCE)

    def test_every_failure_reports_requested_id_reason_and_offset(self):
        s = self.new_scenario()
        ghost = mobid.MobID.new()
        bad = s.add_material(
            'REPORTED', ghost, 1, 0, 100,
            B.DATADEF_PICTURE, 24, 1)
        path = self.path('reported.mxf')
        s.write(path)
        out = self.path('reported.aaf')
        report = aaf2.link_mxf_packages(path, [bad], out)
        failure = report.results[bad]
        self.assertEqual(failure.mob_id, bad)
        self.assertTrue(failure.reason)
        self.assertTrue(failure.message)
        # missing reference points at the source clip record
        self.assertIsInstance(failure.offset, int)
        self.assertGreater(failure.offset, 0)

    def test_duplicate_request_resolved_once(self):
        s = self.new_scenario()
        vid = s.good_video()
        path = self.path('dup_request.mxf')
        s.write(path)
        out = self.path('dup_request.aaf')
        report = aaf2.link_mxf_packages(path, [vid, vid], out)
        # same id requested twice still produces one material mob
        self.assertEqual(report.success, [vid, vid])
        with aaf2.open(out, 'r') as f:
            masters = [m for m in f.content.mobs if m.mob_id == vid]
            self.assertEqual(len(masters), 1)


class ProcessReuseTests(SelectiveMXFTestBase):

    def test_bad_then_good_file_in_same_process(self):
        # damaged file first
        bad_scenario = self.new_scenario()
        ghost = mobid.MobID.new()
        bad_id = bad_scenario.add_material(
            'BAD', ghost, 1, 0, 100,
            B.DATADEF_PICTURE, 24, 1)
        bad_path = self.path('bad_first.mxf')
        bad_scenario.write(bad_path)
        bad_out = self.path('bad_first.aaf')
        bad_report = aaf2.link_mxf_packages(bad_path, [bad_id], bad_out)
        self.assertEqual(bad_report.success, [])

        # a fully legal file afterwards in the same process
        good_scenario = self.new_scenario()
        vid = good_scenario.good_video()
        good_path = self.path('good_after.mxf')
        good_scenario.write(good_path)
        good_out = self.path('good_after.aaf')
        good_report = aaf2.link_mxf_packages(good_path, [vid], good_out)
        self.assertEqual(good_report.success, [vid])
        self.assertTrue(os.path.exists(good_out))


class RollbackTests(SelectiveMXFTestBase):

    def test_link_exception_rolls_back_partial_mobs(self):
        s = self.new_scenario()
        vid = s.good_video()
        path = self.path('rollback.mxf')
        s.write(path)
        out = self.path('rollback.aaf')

        m = mxf.MXFFile(path)
        report, closures, selected = m.plan_linking([vid])
        self.assertIsNone(report['results'][vid])

        with aaf2.open(out, 'w') as f:
            package = selected[0]

            def boom():
                # attach something first to prove rollback removes it
                stray = f.create.MasterMob()
                f.content.mobs.append(stray)
                raise RuntimeError("synthetic link failure")

            package.link = boom
            result = m.link_packages(f, [vid])
            self.assertEqual(result['results'][vid].reason,
                             MXFLinkError.LINK_FAILED)
            self.assertEqual(len(f.content.mobs), 0)

        # the saved file is valid and contains no half built association
        with aaf2.open(out, 'r') as f:
            self.assertEqual(len(f.content.mobs), 0)

    def test_failure_then_success_in_same_aaf(self):
        # a rejected package must not stop a later package linking into the
        # same AAF session
        s = self.new_scenario()
        ghost = mobid.MobID.new()
        bad = s.add_material(
            'BAD', ghost, 1, 0, 100,
            B.DATADEF_PICTURE, 24, 1)
        vid = s.good_video()
        path = self.path('mixed_session.mxf')
        s.write(path)
        out = self.path('mixed_session.aaf')

        with aaf2.open(out, 'w') as f:
            report = f.content.link_external_mxf_packages(path, [bad, vid])
        self.assertEqual(report['success'], [vid])
        with aaf2.open(out, 'r') as f:
            ids = {m.mob_id for m in f.content.mobs}
            self.assertIn(vid, ids)
            self.assertNotIn(bad, ids)


class ContentStorageAPITests(SelectiveMXFTestBase):

    def test_content_storage_method(self):
        s = self.new_scenario()
        vid = s.good_video()
        path = self.path('cs.mxf')
        s.write(path)
        out = self.path('cs.aaf')
        with aaf2.open(out, 'w') as f:
            report = f.content.link_external_mxf_packages(path, [vid])
        self.assertEqual(report['success'], [vid])
        with aaf2.open(out, 'r') as f:
            self.assertIn(vid, {m.mob_id for m in f.content.mobs})


if __name__ == "__main__":
    unittest.main(verbosity=2)
