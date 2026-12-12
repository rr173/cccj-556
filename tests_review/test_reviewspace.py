# -*- coding: utf-8 -*-
"""reviewspace 的完整测试：编辑、意见定位、审片单、归并、崩溃恢复、另存 AAF。

运行：python3 tests_review/test_reviewspace.py
或：  python3 -m unittest discover -s tests_review -t .
"""

import hashlib
import multiprocessing
import os
import shutil
import struct
import sys
import tempfile
import unittest
import wave

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from reviewspace import (ReviewWorkspace, Filler, SourceRef, TrackSegment,
                         SourceSpan, SheetView)
from reviewspace.errors import (CommentError, EditError, RevisionError,
                                SheetError, SquashError, WorkspaceError)
from reviewspace import aafio
from reviewspace.journal import serialize_record

aaf2 = aafio.aaf2

TAPE1_LEN = 192000   # 4 秒 @ 48kHz
TAPE2_LEN = 96000    # 2 秒 @ 48kHz
TRACK_LEN = 168000   # 48000 + 48000 + 24000 + 48000


def make_wav(path, nsamples, seed):
    frames = bytearray(nsamples * 2)
    for i in range(nsamples):
        struct.pack_into('<h', frames, i * 2, ((i * seed) % 2000) - 1000)
    with wave.open(path, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(bytes(frames))


def make_fixture(dirpath):
    """生成一个 AAF：两个内嵌 PCM 的底稿、REVIEW_COMP（一条图片轨 + 一条
    声音轨，声音轨为 空白/源片段/空白/源片段 顺接）、OTHER_COMP（裸单片段）。"""
    wav1 = os.path.join(dirpath, 'tape1.wav')
    wav2 = os.path.join(dirpath, 'tape2.wav')
    make_wav(wav1, TAPE1_LEN, 7)
    make_wav(wav2, TAPE2_LEN, 13)
    aaf_path = os.path.join(dirpath, 'fixture.aaf')
    f = aaf2.open(aaf_path, 'w')
    m1 = f.create.MasterMob('TAPE1')
    f.content.mobs.append(m1)
    m1.import_audio_essence(wav1, edit_rate=48000)
    m2 = f.create.MasterMob('TAPE2')
    f.content.mobs.append(m2)
    m2.import_audio_essence(wav2, edit_rate=48000)

    comp = f.create.CompositionMob('REVIEW_COMP')
    f.content.mobs.append(comp)
    comp.create_picture_slot(edit_rate=25)                      # 槽号 1
    slot = comp.create_empty_sequence_slot(edit_rate=48000,
                                           media_kind='sound')  # 槽号 2
    seq = slot.segment
    fl = f.create.Filler(media_kind='sound')
    fl.length = 48000
    seq.components.append(fl)
    seq.components.append(m1.create_source_clip(slot_id=1, start=48000,
                                                length=48000))
    fl = f.create.Filler(media_kind='sound')
    fl.length = 24000
    seq.components.append(fl)
    seq.components.append(m1.create_source_clip(slot_id=1, start=96000,
                                                length=48000))

    other = f.create.CompositionMob('OTHER_COMP')
    f.content.mobs.append(other)
    oslot = other.create_timeline_slot(edit_rate=48000)         # 槽号 1
    oslot.segment = m2.create_source_clip(slot_id=1, start=0, length=96000)

    f.save()
    f.close()
    return aaf_path, wav1, wav2


def mob_ids(aaf_path):
    f = aaf2.open(aaf_path, 'r')
    try:
        return {m.name: str(m.mob_id) for m in f.content.mobs}
    finally:
        f.close()


def read_track_components(aaf_path, comp_name):
    """直接用 pyaaf2 读某个合成声音轨的组分，用于验证另存结果。"""
    f = aaf2.open(aaf_path, 'r')
    try:
        comp = next(m for m in f.content.mobs
                    if isinstance(m, aaf2.mobs.CompositionMob) and m.name == comp_name)
        for slot in comp.slots:
            if str(slot.media_kind).lower() == 'sound':
                seg = slot.segment
                comps = list(seg.components) if isinstance(
                    seg, aaf2.components.Sequence) else [seg]
                out = []
                for c in comps:
                    if isinstance(c, aaf2.components.SourceClip):
                        out.append(('source', str(c.mob_id), int(c.slot_id),
                                    int(c.start), int(c.length)))
                    else:
                        out.append(('filler', int(c.length)))
                return type(seg).__name__, out
        raise AssertionError('no sound slot')
    finally:
        f.close()


def essence_bytes(aaf_path, source_mob_name):
    f = aaf2.open(aaf_path, 'r')
    try:
        for m in f.content.mobs:
            if type(m).__name__ == 'SourceMob' and m.name == source_mob_name:
                stream = m.essence.open('r')
                chunks = []
                while True:
                    b = stream.read(1 << 20)
                    if not b:
                        break
                    chunks.append(bytes(b))
                return b''.join(chunks)
        raise AssertionError('source mob not found')
    finally:
        f.close()


def wav_frames(path):
    with wave.open(path, 'rb') as w:
        return w.readframes(w.getnframes())


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='reviewspace-test-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.aaf, self.wav1, self.wav2 = make_fixture(self.tmp)
        ids = mob_ids(self.aaf)
        self.tape1 = ids['TAPE1']
        self.tape2 = ids['TAPE2']
        self.fixture_hash = sha256(self.aaf)

    def ws_dir(self, name='ws'):
        return os.path.join(self.tmp, name)

    def make_ws(self, name='ws', **kw):
        kw.setdefault('composition', 'REVIEW_COMP')
        kw.setdefault('slot_id', 2)
        return ReviewWorkspace.create(self.ws_dir(name), self.aaf, **kw)

    def open_ws(self, name='ws'):
        return ReviewWorkspace.open(self.ws_dir(name))

    def exp0(self):
        return [
            TrackSegment('filler', 0, 48000, None),
            TrackSegment('source', 48000, 48000, SourceSpan(self.tape1, 1, 48000)),
            TrackSegment('filler', 96000, 24000, None),
            TrackSegment('source', 120000, 48000, SourceSpan(self.tape1, 1, 96000)),
        ]


class TestCreate(Base):
    def test_create_reads_version0(self):
        ws = self.make_ws()
        self.assertEqual(ws.current_revision, 0)
        self.assertEqual(ws.segments(), self.exp0())
        self.assertEqual(ws.segments(0), self.exp0())
        self.assertEqual(ws.track_length(), TRACK_LEN)
        self.assertEqual(ws.revisions(), [0])
        # 原 AAF 保持原样
        self.assertEqual(sha256(self.aaf), self.fixture_hash)

    def test_single_segment_track(self):
        ws = ReviewWorkspace.create(self.ws_dir('ws2'), self.aaf,
                                    composition='OTHER_COMP')
        self.assertEqual(ws.segments(),
                         [TrackSegment('source', 0, 96000,
                                       SourceSpan(self.tape2, 1, 0))])

    def test_create_errors(self):
        with self.assertRaises(WorkspaceError):
            ReviewWorkspace.create(self.ws_dir('a'), self.aaf,
                                   composition='NO_SUCH_COMP')
        with self.assertRaises(WorkspaceError):  # 槽号 1 是图片轨
            ReviewWorkspace.create(self.ws_dir('b'), self.aaf,
                                   composition='REVIEW_COMP', slot_id=1)
        with self.assertRaises(WorkspaceError):
            ReviewWorkspace.create(self.ws_dir('c'), self.aaf,
                                   composition='REVIEW_COMP', track_index=5)
        ws = self.make_ws()
        with self.assertRaises(WorkspaceError):  # 目录非空
            ReviewWorkspace.create(self.ws_dir('ws'), self.aaf,
                                   composition='REVIEW_COMP', slot_id=2)
        with self.assertRaises(WorkspaceError):  # 不是工作区
            ReviewWorkspace.open(self.tmp)


class TestEdit(Base):
    def test_replace_filler_changes_length(self):
        ws = self.make_ws()
        rev = ws.replace(48000, 96000, Filler(1000))
        self.assertEqual(rev, 1)
        self.assertEqual(ws.current_revision, 1)
        self.assertEqual(ws.segments(), [
            TrackSegment('filler', 0, 48000, None),
            TrackSegment('filler', 48000, 1000, None),
            TrackSegment('filler', 49000, 24000, None),
            TrackSegment('source', 73000, 48000, SourceSpan(self.tape1, 1, 96000)),
        ])
        self.assertEqual(ws.track_length(), 121000)
        # 旧修订仍可查且不变
        self.assertEqual(ws.segments(0), self.exp0())

    def test_replace_source_insert_delete(self):
        ws = self.make_ws()
        self.assertEqual(ws.replace(48000, 96000,
                                    SourceRef(self.tape2, 1, 48000, 24000)), 1)
        self.assertEqual(ws.insert(0, Filler(100)), 2)
        self.assertEqual(ws.delete(100, 48100), 3)
        self.assertEqual(ws.segments(), [
            TrackSegment('filler', 0, 100, None),
            TrackSegment('source', 100, 24000, SourceSpan(self.tape2, 1, 48000)),
            TrackSegment('filler', 24100, 24000, None),
            TrackSegment('source', 48100, 48000, SourceSpan(self.tape1, 1, 96000)),
        ])
        self.assertEqual(ws.track_length(), 96100)

    def test_edit_out_of_bounds_rejected(self):
        ws = self.make_ws()
        bad_mob = ('urn:smpte:umid:060a2b34.01010105.01010f20.13000000.'
                   '00000000.00000000.00000000.00000000')
        bad_edits = [
            lambda: ws.replace(-1, 10, Filler(1)),
            lambda: ws.replace(0, TRACK_LEN + 1, Filler(1)),
            lambda: ws.replace(100, 50, Filler(1)),
            lambda: ws.replace(0, 0, None),
            lambda: ws.delete(0, 0),
            lambda: ws.replace(0, 10, Filler(0)),
            lambda: ws.replace(0, 10, SourceRef(bad_mob, 1, 0, 100)),
            lambda: ws.replace(0, 10, SourceRef(self.tape1, 99, 0, 100)),
            lambda: ws.replace(0, 10, SourceRef(self.tape1, 1, -5, 100)),
            lambda: ws.replace(0, 10, SourceRef(self.tape1, 1, 0, 0)),
            lambda: ws.replace(0, 10, SourceRef(self.tape1, 1, 191000, 2000)),
            lambda: ws.replace(0, 10, SourceRef(self.tape2, 1, 96000, 1)),
            lambda: ws.insert(TRACK_LEN + 1, Filler(1)),
            lambda: ws.replace(0, 10, object()),
        ]
        for call in bad_edits:
            with self.assertRaises(EditError):
                call()
        # 轨道保持原样
        self.assertEqual(ws.current_revision, 0)
        self.assertEqual(ws.segments(), self.exp0())

    def test_reopen_preserves_state(self):
        ws = self.make_ws()
        ws.replace(0, 48000, Filler(1000))
        cid = ws.add_comment(1, 100, 200, 'hello')
        sid = ws.checkout()
        ws2 = self.open_ws()
        self.assertEqual(ws2.current_revision, 1)
        self.assertEqual(ws2.segments(), ws.segments())
        comments = ws2.comments()
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0].id, cid)
        self.assertEqual(comments[0].rev, 1)
        self.assertEqual((comments[0].start, comments[0].end), (100, 200))
        self.assertEqual(comments[0].positions, ((100, 200),))
        self.assertFalse(comments[0].removed)
        self.assertEqual(ws2.sheets(), [SheetView(sid, 1)])
        # 重开后审片单仍可交意见
        ws2.sheet_comment(sid, 300, 400, 'offline')
        self.assertEqual(len(ws2.comments()), 2)


class TestSaveAaf(Base):
    def test_save_aaf(self):
        ws = self.make_ws()
        ws.replace(48000, 96000, SourceRef(self.tape2, 1, 48000, 24000))
        ws.insert(0, Filler(12000))
        ws.delete(108000, 156000)   # 删掉整段 clip B
        self.assertEqual(ws.current_revision, 3)
        out = os.path.join(self.tmp, 'out.aaf')
        ws.save_aaf(out)

        kind, comps = read_track_components(out, 'REVIEW_COMP')
        self.assertEqual(kind, 'Sequence')
        self.assertEqual(comps, [
            ('filler', 12000),
            ('filler', 48000),
            ('source', self.tape2, 1, 48000, 24000),
            ('filler', 24000),
        ])
        # 其他对象保留：OTHER_COMP 的轨、图片轨、mob 列表
        kind2, comps2 = read_track_components(out, 'OTHER_COMP')
        self.assertEqual(kind2, 'SourceClip')
        self.assertEqual(comps2, [('source', self.tape2, 1, 0, 96000)])
        f = aaf2.open(out, 'r')
        names = sorted(m.name for m in f.content.mobs)
        comp = next(m for m in f.content.mobs if m.name == 'REVIEW_COMP')
        pic = [s for s in comp.slots if str(s.media_kind).lower() == 'picture']
        self.assertEqual(len(pic), 1)
        self.assertEqual(int(pic[0].edit_rate), 25)
        f.close()
        self.assertEqual(names, ['OTHER_COMP', 'REVIEW_COMP',
                                 'TAPE1', 'TAPE1.PHYS', 'TAPE2', 'TAPE2.PHYS'])
        # 媒体字节保留
        self.assertEqual(essence_bytes(out, 'TAPE1.PHYS'), wav_frames(self.wav1))
        self.assertEqual(essence_bytes(out, 'TAPE2.PHYS'), wav_frames(self.wav2))
        # 原 AAF 与工作区内的第 0 版都保持原样
        self.assertEqual(sha256(self.aaf), self.fixture_hash)
        self.assertEqual(sha256(os.path.join(self.ws_dir(), 'original.aaf')),
                         self.fixture_hash)
        # 另存不影响工作区继续使用
        self.assertEqual(ws.current_revision, 3)
        ws.delete(0, 12000)
        self.assertEqual(ws.current_revision, 4)

    def test_save_aaf_single_and_empty(self):
        ws = ReviewWorkspace.create(self.ws_dir('ws'), self.aaf,
                                    composition='OTHER_COMP')
        ws.delete(0, 48000)
        out = os.path.join(self.tmp, 'single.aaf')
        ws.save_aaf(out)
        kind, comps = read_track_components(out, 'OTHER_COMP')
        self.assertEqual(kind, 'SourceClip')   # 只剩一个片段时不包 Sequence
        self.assertEqual(comps, [('source', self.tape2, 1, 48000, 48000)])

        ws.delete(0, 48000)
        self.assertEqual(ws.track_length(), 0)
        out2 = os.path.join(self.tmp, 'empty.aaf')
        ws.save_aaf(out2)
        kind, comps = read_track_components(out2, 'OTHER_COMP')
        self.assertEqual(kind, 'Sequence')
        self.assertEqual(comps, [])


class TestComments(Base):
    def test_comment_follows_content(self):
        ws = self.make_ws()
        cid = ws.add_comment(0, 49000, 57000, 'boom')
        ws.replace(0, 48000, Filler(96000))          # 前面拉长，意见平移
        c = ws.comments()[0]
        self.assertEqual(c.id, cid)
        self.assertEqual(c.positions, ((97000, 105000),))
        ws.insert(100000, Filler(5000))              # 中间插入，意见分成两段
        self.assertEqual(ws.comments()[0].positions,
                         ((97000, 100000), (105000, 110000)))
        ws.delete(96000, 144000)                     # 所圈内容全部删掉
        c = ws.comments()[0]
        self.assertEqual(c.positions, ())
        self.assertTrue(c.removed)
        # 意见仍可查：原修订、原区间保留
        self.assertEqual(c.rev, 0)
        self.assertEqual((c.start, c.end), (49000, 57000))
        self.assertEqual(c.text, 'boom')

    def test_inserted_same_source_not_in_comment(self):
        ws = self.make_ws()
        ws.add_comment(0, 48000, 96000, 'whole clip A')
        # 在意见范围中间插入一段同一底带同一段录音：不属于该意见
        ws.insert(72000, SourceRef(self.tape1, 1, 48000, 48000))
        self.assertEqual(ws.comments()[0].positions,
                         ((48000, 72000), (120000, 144000)))
        # 删掉原内容后意见标为已移除，哪怕轨道上还有同一段录音
        ws.delete(48000, 72000)
        ws.delete(96000, 120000)
        c = ws.comments()[0]
        self.assertTrue(c.removed)
        self.assertEqual(c.positions, ())
        # 插入的那段录音仍在轨道上
        self.assertIn(TrackSegment('source', 48000, 48000,
                                   SourceSpan(self.tape1, 1, 48000)),
                      ws.segments())

    def test_split_merge_invariance(self):
        ws = self.make_ws()
        ws.add_comment(0, 48000, 96000, 'x')
        ws.insert(72000, Filler(1000))
        self.assertEqual(ws.comments()[0].positions,
                         ((48000, 72000), (73000, 97000)))
        ws.delete(72000, 73000)     # 去掉插入的空白后两段重新相邻，合并显示
        self.assertEqual(ws.comments()[0].positions, ((48000, 96000),))

    def test_comment_on_old_revision(self):
        ws = self.make_ws()
        ws.replace(0, 48000, Filler(1000))   # rev1：clip A 移到 [1000, 49000)
        ws.insert(0, Filler(500))            # rev2：clip A 移到 [1500, 49500)
        cid = ws.add_comment(1, 2000, 5000, 'on rev1')
        c = ws.comments()[0]
        self.assertEqual(c.id, cid)
        self.assertEqual(c.rev, 1)
        self.assertEqual((c.start, c.end), (2000, 5000))
        self.assertEqual(c.positions, ((2500, 5500),))

    def test_comment_validation(self):
        ws = self.make_ws()
        with self.assertRaises(CommentError):
            ws.add_comment(0, -1, 10, 'x')
        with self.assertRaises(CommentError):
            ws.add_comment(0, 0, TRACK_LEN + 1, 'x')
        with self.assertRaises(CommentError):
            ws.add_comment(0, 100, 100, 'x')
        with self.assertRaises(RevisionError):
            ws.add_comment(99, 0, 10, 'x')
        self.assertEqual(ws.comments(), [])


class TestSheets(Base):
    def test_sheet_offline_flow(self):
        ws = self.make_ws()
        ws.replace(0, 48000, Filler(1000))   # rev1
        sid = ws.checkout()                  # 钉住 rev1
        ws.insert(0, Filler(500))            # rev2
        # 断网后重开（跨进程）：审片单仍有效，能看原稿、交意见
        ws2 = self.open_ws()
        self.assertEqual(ws2.sheet_revision(sid), 1)
        self.assertEqual(ws2.sheets(), [SheetView(sid, 1)])
        self.assertEqual(ws2.segments(1), ws.segments(1))
        cid = ws2.sheet_comment(sid, 2000, 5000, 'late note')
        c = ws2.comments()[0]
        self.assertEqual(c.id, cid)
        self.assertEqual(c.rev, 1)
        self.assertEqual(c.sheet, sid)
        self.assertEqual(c.positions, ((2500, 5500),))
        # 主动归还后失效，且跨重开保持
        ws2.return_sheet(sid)
        self.assertEqual(ws2.sheets(), [])
        with self.assertRaises(SheetError):
            ws2.sheet_comment(sid, 1, 2, 'x')
        ws3 = self.open_ws()
        with self.assertRaises(SheetError):
            ws3.sheet_comment(sid, 1, 2, 'x')
        self.assertEqual(len(ws3.comments()), 1)
        with self.assertRaises(SheetError):
            ws3.sheet_comment(999, 1, 2, 'x')

    def test_late_sheet_comment_matches_early(self):
        # A：领单时就交了意见，再做编辑
        ws_a = self.make_ws('wsA')
        ws_a.add_comment(0, 49000, 57000, 'same note')
        ws_a.replace(0, 48000, Filler(1000))
        ws_a.insert(2000, Filler(500))
        ws_a = self.open_ws('wsA')
        pos_a = ws_a.comments()[0].positions

        # B：领单后断网，做完同样编辑才凭单补交同一条意见
        ws_b = self.make_ws('wsB')
        sid = ws_b.checkout()
        ws_b.replace(0, 48000, Filler(1000))
        ws_b.insert(2000, Filler(500))
        ws_b = self.open_ws('wsB')
        ws_b.sheet_comment(sid, 49000, 57000, 'same note')
        pos_b = ws_b.comments()[0].positions

        self.assertEqual(pos_a, ((2500, 10500),))
        self.assertEqual(pos_b, pos_a)
        self.assertEqual(ws_b.comments()[0].rev, ws_a.comments()[0].rev)


class TestSquash(Base):
    def _build_history(self, ws):
        ws.replace(0, 48000, Filler(24000))      # rev1
        ws.insert(100, Filler(100))              # rev2
        ws.delete(200, 300)                      # rev3
        ws.replace(50000, 50100, Filler(100))    # rev4

    def test_squash(self):
        ws = self.make_ws()
        self._build_history(ws)
        c0 = ws.add_comment(0, 49000, 57000, 'on rev0')
        sid = ws.checkout(rev=1)                 # 审片单钉住 rev1
        c1 = ws.add_comment(1, 25000, 26000, 'on rev1')
        ws.squash(2)

        # 可查性：当前稿、未归并的、有效审片单钉住的仍可查
        self.assertFalse(ws.queryable(0))
        self.assertTrue(ws.queryable(1))
        self.assertFalse(ws.queryable(2))
        self.assertTrue(ws.queryable(3))
        self.assertTrue(ws.queryable(4))
        with self.assertRaises(RevisionError):
            ws.segments(0)
        with self.assertRaises(RevisionError):
            ws.segments(2)
        self.assertTrue(ws.segments(1))
        self.assertTrue(ws.segments(3))
        with self.assertRaises(RevisionError):
            ws.add_comment(0, 10, 20, 'x')

        # 已有意见照常定位到当前稿
        cmap = {c.id: c for c in ws.comments()}
        self.assertEqual(cmap[c0].positions, ((25000, 33000),))
        self.assertEqual(cmap[c1].positions, ((25000, 26000),))

        # 归并后可以继续从有效审片单交意见、确认新编辑
        c2 = ws.sheet_comment(sid, 25000, 26000, 'late via sheet')
        self.assertEqual({c.id: c for c in ws.comments()}[c2].positions,
                         ((25000, 26000),))
        self.assertEqual(ws.delete(0, 100), 5)

        # 归还审片单后，被归并的 rev1 不再可查
        ws.return_sheet(sid)
        self.assertFalse(ws.queryable(1))
        with self.assertRaises(RevisionError):
            ws.segments(1)

        # 重开后规则不变
        ws2 = self.open_ws()
        self.assertFalse(ws2.queryable(0))
        self.assertFalse(ws2.queryable(1))
        self.assertFalse(ws2.queryable(2))
        self.assertTrue(ws2.queryable(3))
        self.assertTrue(ws2.queryable(5))
        cmap2 = {c.id: c for c in ws2.comments()}
        self.assertEqual(cmap2[c0].positions, ((24900, 32900),))

        # 非法归并
        with self.assertRaises(SquashError):
            ws2.squash(2)
        with self.assertRaises(SquashError):
            ws2.squash(1)
        with self.assertRaises(SquashError):
            ws2.squash(999)


def _child_edit_crash_before_fsync(wsdir):
    """子进程：编辑记录写了一半就被强杀（未确认）。"""
    from reviewspace import journal

    def crash_append(self, record):
        blob = journal.serialize_record(record)
        with open(self.path, 'ab') as fh:
            fh.write(blob[:len(blob) // 2])
            fh.flush()
        os._exit(1)  # fsync 之前崩溃
    journal.Journal.append = crash_append
    ws = ReviewWorkspace.open(wsdir)
    ws.replace(0, 48000, Filler(1000))


def _child_edit_crash_after_fsync(wsdir):
    """子进程：编辑记录已 fsync（已确认）后被强杀。"""
    from reviewspace import journal
    orig_append = journal.Journal.append

    def crash_append(self, record):
        orig_append(self, record)
        os._exit(1)  # 确认之后、返回调用方之前崩溃
    journal.Journal.append = crash_append
    ws = ReviewWorkspace.open(wsdir)
    ws.replace(0, 48000, Filler(1000))


class TestCrashRecovery(Base):
    def _snapshot(self, ws):
        return (ws.current_revision, ws.segments(), ws.comments(), ws.sheets())

    def test_process_killed_mid_write(self):
        self.make_ws()
        p = multiprocessing.Process(target=_child_edit_crash_before_fsync,
                                    args=(self.ws_dir(),))
        p.start()
        p.join()
        self.assertNotEqual(p.exitcode, 0)
        ws2 = self.open_ws()
        # 未确认的一次操作完整撤回，轨道保持原样
        self.assertEqual(ws2.current_revision, 0)
        self.assertEqual(ws2.segments(), self.exp0())
        # 编辑端可以继续定剪
        self.assertEqual(ws2.delete(0, 48000), 1)

    def test_process_killed_after_confirm(self):
        self.make_ws()
        p = multiprocessing.Process(target=_child_edit_crash_after_fsync,
                                    args=(self.ws_dir(),))
        p.start()
        p.join()
        self.assertNotEqual(p.exitcode, 0)
        ws2 = self.open_ws()
        # 已确认的编辑完整保留
        self.assertEqual(ws2.current_revision, 1)
        self.assertEqual(ws2.track_length(), 121000)

    def test_torn_tail_rolled_back(self):
        ws = self.make_ws()
        ws.replace(0, 48000, Filler(1000))
        ws.add_comment(1, 100, 200, 'a')
        ws.checkout()
        before = self._snapshot(ws)

        # 模拟进程在写一条编辑记录途中被强杀：日志尾部留下半帧
        journal_path = os.path.join(self.ws_dir(), 'journal.log')
        rec = {'op': 'edit', 'rev': 2, 'pieces': {}, 'track': [[1, 0, 1]]}
        blob = serialize_record(rec)
        with open(journal_path, 'ab') as fh:
            fh.write(blob[:len(blob) // 2])

        ws2 = self.open_ws()
        self.assertEqual(self._snapshot(ws2), before)   # 未确认的操作完整撤回
        self.assertEqual(ws2.delete(96000, 120000), 2)  # 可以继续定剪
        ws3 = self.open_ws()
        self.assertEqual(ws3.current_revision, 2)
        # 日志完整可读，没有残留半帧
        from reviewspace.journal import Journal
        records, good = Journal(journal_path).read_all()
        self.assertEqual(good, os.path.getsize(journal_path))

    def test_garbage_tail_ignored(self):
        ws = self.make_ws()
        ws.replace(0, 48000, Filler(1000))
        before = self._snapshot(ws)
        with open(os.path.join(self.ws_dir(), 'journal.log'), 'ab') as fh:
            fh.write(os.urandom(64))
        ws2 = self.open_ws()
        self.assertEqual(self._snapshot(ws2), before)

    def test_confirmed_ops_survive(self):
        ws = self.make_ws()
        ws.replace(0, 48000, Filler(1000))
        ws.add_comment(1, 100, 200, 'a')
        sid = ws.checkout()
        ws.sheet_comment(sid, 300, 400, 'b')
        ws.squash(0)
        before = self._snapshot(ws)
        ws2 = self.open_ws()
        self.assertEqual(self._snapshot(ws2), before)   # 已确认的完整保留


class TestMultiInstance(Base):
    def test_two_instances_same_workspace(self):
        ws1 = self.make_ws()
        ws2 = self.open_ws()
        rev = ws1.replace(0, 48000, Filler(1000))
        self.assertEqual(ws2.current_revision, 0)   # 未刷新时看到的是旧状态
        ws2.refresh()
        self.assertEqual(ws2.current_revision, rev)
        cid = ws2.add_comment(rev, 100, 200, 'from ws2')
        ws1.refresh()
        self.assertEqual([c.id for c in ws1.comments()], [cid])
        sid = ws2.checkout()
        ws1.refresh()
        ws1.sheet_comment(sid, 300, 400, 'from ws1')
        ws3 = self.open_ws()
        self.assertEqual(len(ws3.comments()), 2)
        self.assertEqual(ws3.sheets(), [SheetView(sid, rev)])


if __name__ == '__main__':
    unittest.main(verbosity=2)
