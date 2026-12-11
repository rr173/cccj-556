"""
Scenario builder: an OP-Atom MXF containing several material packages
(some good, some deliberately damaged) plus shared source packages.
"""
from __future__ import (
    unicode_literals,
    absolute_import,
    print_function,
    division,
    )

from . import mxf_builder as B


class Scenario(object):
    def __init__(self):
        self.locators = []
        # two shared source packages: one picture, one sound
        self.pic_locator = B.make_network_locator(
            'file:///mxf_fixture/picture.mxf')
        self.locators.append(self.pic_locator)
        self.pic_desc = B.make_cdci_descriptor(locator=self.pic_locator)
        self.pic_seq = B.make_sequence([], B.DATADEF_PICTURE, length=240)
        self.pic_track = B.make_track(1, self.pic_seq, 24, 1)
        self.pic_src, self.pic_src_id = B.make_source_package(
            'PIC_SRC', [self.pic_track], self.pic_desc)

        self.snd_locator = B.make_network_locator(
            'file:///mxf_fixture/sound.mxf')
        self.locators.append(self.snd_locator)
        self.snd_desc = B.make_pcm_descriptor(locator=self.snd_locator)
        self.snd_seq = B.make_sequence([], B.DATADEF_SOUND, length=48000)
        self.snd_track = B.make_track(1, self.snd_seq, 48000, 1)
        self.snd_src, self.snd_src_id = B.make_source_package(
            'SND_SRC', [self.snd_track], self.snd_desc)

        # a third, standalone source package with a timecode track
        self.tc = B.make_timecode(start=3600, fps=24, length=240)
        self.tc_track = B.make_track(2, self.tc, 24, 1)
        self.filler = B.make_filler(100)
        self.tc_seq = B.make_sequence([self.filler], B.DATADEF_PICTURE,
                                     length=100)
        self.tc_pic_track = B.make_track(1, self.tc_seq, 24, 1)
        self.tc_locator = B.make_network_locator(
            'file:///mxf_fixture/tc.mxf')
        self.locators.append(self.tc_locator)
        self.tc_desc = B.make_cdci_descriptor(locator=self.tc_locator)
        self.tc_src, self.tc_src_id = B.make_source_package(
            'TC_SRC', [self.tc_pic_track, self.tc_track], self.tc_desc)

        self.material = {}

    def add_material(self, name, source_id, slot_id, start, length,
                     datadef, edit_num, edit_den, components=None,
                     tracks=None):
        if components is None:
            clip = B.make_source_clip(source_id, slot_id, start, length,
                                      datadef)
            components = [clip]
        seq = B.make_sequence(components, datadef, length=length)
        track = B.make_track(1, seq, edit_num, edit_den)
        if tracks is None:
            tracks = [track]
        pkg, mob_id = B.make_material_package(name, tracks)
        self.material[name] = {
            'package': pkg,
            'mob_id': mob_id,
            'tracks': tracks,
            'sequence': seq,
            'components': components,
        }
        return mob_id

    def good_video(self):
        return self.add_material(
            'GOOD_VIDEO', self.pic_src_id, 1, 0, 240,
            B.DATADEF_PICTURE, 24, 1)

    def good_audio(self):
        return self.add_material(
            'GOOD_AUDIO', self.snd_src_id, 1, 0, 48000,
            B.DATADEF_SOUND, 48000, 1)

    def good_with_filler_timecode(self):
        clip = B.make_source_clip(self.tc_src_id, 1, 0, 100,
                                  B.DATADEF_PICTURE)
        tc = B.make_timecode(start=0, fps=24, length=100)
        return self.add_material(
            'GOOD_TC', self.tc_src_id, 1, 0, 200,
            B.DATADEF_PICTURE, 24, 1,
            components=[clip, self.filler, tc])

    def records(self, extra=None):
        out = [self.pic_desc, self.snd_desc, self.tc_desc]
        out += self.locators
        out += [
               self.pic_seq, self.pic_track, self.pic_src,
               self.snd_seq, self.snd_track, self.snd_src,
               self.tc, self.tc_track, self.filler, self.tc_seq,
               self.tc_pic_track, self.tc_src]
        for item in self.material.values():
            out.extend(item['tracks'])
            out.append(item['sequence'])
            out.extend(item['components'])
            out.append(item['package'])
        if extra:
            out.extend(extra)
        # shared records (e.g. a filler used by several sequences) are only
        # emitted once, exactly like a real MXF file
        unique = []
        seen = set()
        for record in out:
            if record.instance_id in seen:
                continue
            seen.add(record.instance_id)
            unique.append(record)
        return unique

    def write(self, path):
        ed_pic = B.make_essence_data(self.pic_src_id)
        ed_snd = B.make_essence_data(self.snd_src_id)
        ed_tc = B.make_essence_data(self.tc_src_id)
        packages = [item['package'] for item in self.material.values()]
        packages += [self.pic_src, self.snd_src, self.tc_src]
        cs = B.make_content_storage(
            packages, [ed_pic, ed_snd, ed_tc])
        preface = B.make_preface(cs)
        records = [preface, cs] + self.records(
            extra=[ed_pic, ed_snd, ed_tc])
        return B.build_mxf_with_offsets(path, records)
