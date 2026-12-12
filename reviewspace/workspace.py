# -*- coding: utf-8 -*-
"""可重开的审片工作区。

一个工作区目录管理本地 AAF 中指定合成的一条声音轨：

* 原 AAF 复制为 ``original.aaf`` 作为第 0 版，永不再修改；
* 每次确认的编辑 / 意见 / 领单 / 还单 / 归并都是 ``journal.log`` 里一条
  原子追加的记录，崩溃后重开只会丢失未确认的半条记录；
* 意见按圈选时的内容（piece）定位，重开后当前稿与意见定位互相对应；
* 多进程同时使用时，每次变更都在文件锁内先重放日志再追加，
  只读接口使用内存状态，可用 :meth:`ReviewWorkspace.refresh` 同步。
"""

import contextlib
import fcntl
import json
import os
import shutil

from . import aafio, model
from .errors import (CommentError, EditError, RevisionError, SheetError,
                     SquashError, WorkspaceError)
from .journal import Journal
from .model import (SAMPLE_RATE, CommentView, Filler, SheetView, SourceRef)

META_FILE = 'meta.json'
JOURNAL_FILE = 'journal.log'
ORIGINAL_FILE = 'original.aaf'
LOCK_FILE = 'lock'
FORMAT = 1


class _State(object):
    """由日志重放得到的全部可变状态。"""

    def __init__(self):
        self.pieces = {}        # piece_id -> piece 描述
        self.tracks = {}        # 修订号 -> atom 序列
        self.current = 0        # 当前稿修订号
        self.comments = []      # 意见记录，按 id 顺序
        self.sheets = {}        # 审片单号 -> {'rev': int, 'returned': bool}
        self.squash_upto = -1   # 已归并到的修订号（含），-1 表示未归并
        self.next_comment = 1
        self.next_sheet = 1


def _pinned_revisions(st):
    return {s['rev'] for s in st.sheets.values() if not s['returned']}


def _is_queryable(st, rev):
    """修订是否仍可查：当前稿、未归并的修订、有效审片单钉住的修订。"""
    if rev not in st.tracks:
        return False
    if rev == st.current or rev > st.squash_upto:
        return True
    return rev in _pinned_revisions(st)


def _apply_record(st, rec):
    op = rec.get('op')
    if op == 'init':
        st.pieces = {int(k): v for k, v in rec['pieces'].items()}
        st.tracks = {0: [tuple(a) for a in rec['track']]}
        st.current = 0
    elif op == 'edit':
        st.pieces.update({int(k): v for k, v in rec['pieces'].items()})
        st.tracks[int(rec['rev'])] = [tuple(a) for a in rec['track']]
        st.current = int(rec['rev'])
    elif op == 'comment':
        st.comments.append(rec)
        st.next_comment = max(st.next_comment, int(rec['id']) + 1)
    elif op == 'checkout':
        st.sheets[int(rec['sheet'])] = {'rev': int(rec['rev']), 'returned': False}
        st.next_sheet = max(st.next_sheet, int(rec['sheet']) + 1)
    elif op == 'return':
        st.sheets[int(rec['sheet'])]['returned'] = True
    elif op == 'squash':
        st.squash_upto = max(st.squash_upto, int(rec['upto']))
    else:
        raise WorkspaceError('日志中含有未知操作：%r' % (op,))


class ReviewWorkspace(object):
    """针对一个本地 AAF 中指定合成的一条声音轨的审片工作区。"""

    # ------------------------------------------------------------ 建立 / 打开

    @classmethod
    def create(cls, workdir, aaf_path, composition=None, composition_mob_id=None,
               slot_id=None, track_index=1):
        """以 aaf_path 为第 0 版，在 workdir 建立工作区。

        轨道由 composition（合成名）或 composition_mob_id 指定；再用 slot_id
        或 track_index（第几条声音轨，从 1 数）指定声音轨。原 AAF 保持原样。
        """
        if os.path.isdir(workdir) and os.listdir(workdir):
            raise WorkspaceError('工作区目录非空：%s' % workdir)
        info, components = aafio.load_track(
            aaf_path, composition_name=composition,
            composition_mob_id=composition_mob_id,
            slot_id=slot_id, track_index=track_index)

        pieces, atoms = {}, []
        for i, spec in enumerate(components):
            pid = i + 1
            pieces[pid] = dict(spec)
            atoms.append((pid, 0, spec['length']))

        os.makedirs(workdir, exist_ok=True)
        original = os.path.join(workdir, ORIGINAL_FILE)
        shutil.copyfile(aaf_path, original)
        with open(original, 'rb') as fh:
            os.fsync(fh.fileno())

        journal = Journal(os.path.join(workdir, JOURNAL_FILE))
        rec = {'op': 'init',
               'pieces': {str(k): v for k, v in pieces.items()},
               'track': [list(a) for a in atoms]}
        journal.append(rec)

        meta = {'format': FORMAT, 'sample_rate': SAMPLE_RATE,
                'composition_mob_id': info['composition_mob_id'],
                'composition_name': info['composition_name'],
                'slot_id': info['slot_id'],
                'original_aaf': ORIGINAL_FILE}
        tmp = os.path.join(workdir, META_FILE + '.tmp')
        with open(tmp, 'w') as fh:
            json.dump(meta, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, os.path.join(workdir, META_FILE))
        aafio._fsync_dir(workdir)
        return cls.open(workdir)

    @classmethod
    def open(cls, workdir):
        """重开工作区：重放日志、截断未确认的半条记录。"""
        meta_path = os.path.join(workdir, META_FILE)
        if not os.path.isfile(meta_path):
            raise WorkspaceError('不是审片工作区目录：%s' % workdir)
        with open(meta_path) as fh:
            meta = json.load(fh)
        if meta.get('format') != FORMAT:
            raise WorkspaceError('不支持的工作区格式：%r' % meta.get('format'))
        ws = cls(workdir, meta)
        ws.refresh()
        return ws

    def __init__(self, workdir, meta):
        self._dir = workdir
        self._meta = meta
        self._original = os.path.join(workdir, meta['original_aaf'])
        self._journal = Journal(os.path.join(workdir, JOURNAL_FILE))
        self._lock_path = os.path.join(workdir, LOCK_FILE)
        self._st = None
        self._catalog = None

    # ------------------------------------------------------------ 持久化基础

    @contextlib.contextmanager
    def _locked(self):
        fh = open(self._lock_path, 'a+b')
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()

    def _reload_locked(self):
        records, good = self._journal.read_all()
        if not records or records[0].get('op') != 'init':
            raise WorkspaceError('工作区日志损坏：缺少初始记录')
        if good < os.path.getsize(self._journal.path):
            # 崩溃留下的半条记录：完整撤回
            self._journal.truncate(good)
        st = _State()
        for rec in records:
            _apply_record(st, rec)
        self._st = st
        self._catalog = aafio.build_catalog(self._original)

    def refresh(self):
        """重新从磁盘加载状态（多进程使用时同步其他进程的变更）。"""
        with self._locked():
            self._reload_locked()

    def _mutate(self, build):
        """在锁内重放日志、构造并原子追加一条记录，然后应用到内存状态。"""
        with self._locked():
            self._reload_locked()
            rec, result = build(self._st)
            self._journal.append(rec)
            _apply_record(self._st, rec)
            return result

    # ------------------------------------------------------------ 查阅

    @property
    def current_revision(self):
        """当前稿的修订号。"""
        return self._st.current

    def queryable(self, rev):
        """该修订号现在是否仍可查。"""
        return _is_queryable(self._st, rev)

    def revisions(self):
        """所有仍可查的修订号，升序。"""
        return sorted(r for r in self._st.tracks if _is_queryable(self._st, r))

    def _require_queryable(self, st, rev):
        if not _is_queryable(st, rev):
            raise RevisionError('修订 %d 不存在或已被归并，不能直接查阅' % rev)

    def track_length(self, rev=None):
        """某个仍可查修订的轨道总长（采样位置数）。"""
        st = self._st
        rev = st.current if rev is None else rev
        self._require_queryable(st, rev)
        return model.track_length(st.tracks[rev])

    def segments(self, rev=None):
        """读取某个仍可查修订的轨道片段及源位置（TrackSegment 列表）。"""
        st = self._st
        rev = st.current if rev is None else rev
        self._require_queryable(st, rev)
        return model.segments(st.tracks[rev], st.pieces)

    # ------------------------------------------------------------ 编辑

    def _validate_source(self, ref):
        if ref.start < 0:
            raise EditError('源录音起点不能为负：%d' % ref.start)
        if ref.length <= 0:
            raise EditError('源录音长度必须为正：%d' % ref.length)
        slots = self._catalog.get(str(ref.mob_id))
        if slots is None:
            raise EditError('AAF 中没有 MobID 为 %s 的底稿' % (ref.mob_id,))
        info = slots.get(int(ref.track))
        if info is None:
            raise EditError('底稿 %s 中没有源轨号 %s' % (ref.mob_id, ref.track))
        if info['media_kind'] != 'sound':
            raise EditError('底稿 %s 的源轨 %s 不是声音轨' % (ref.mob_id, ref.track))
        if info['edit_rate'] != float(SAMPLE_RATE):
            raise EditError('源轨编辑率不是每秒 %d 个采样位置' % SAMPLE_RATE)
        if info['origin'] != 0:
            raise EditError('源轨原点不为零')
        if (info['length'] is not None
                and ref.start + ref.length > info['length']):
            raise EditError('源录音区间 [%d, %d) 超出源轨长度 %d'
                            % (ref.start, ref.start + ref.length, info['length']))

    def replace(self, start, end, replacement):
        """把当前稿的 [start, end) 换成 replacement，返回新修订号。

        replacement 为 Filler（一段空白）、SourceRef（一段底稿源录音）或
        None（直接删掉该区间）。区间长度可以与替换内容不同，后面的内容
        随之移动；start == end 且 replacement 非 None 时即为在该位置插入。
        越界的编辑抛出 EditError，轨道保持原样。
        """
        def build(st):
            atoms = st.tracks[st.current]
            tlen = model.track_length(atoms)
            if not (0 <= start <= end <= tlen):
                raise EditError('区间 [%s, %s) 超出轨道长度 %d' % (start, end, tlen))
            new_pieces, repl_atoms = {}, []
            if replacement is None:
                if start == end:
                    raise EditError('删除的区间为空')
            else:
                if isinstance(replacement, Filler):
                    if replacement.length <= 0:
                        raise EditError('空白长度必须为正：%s' % replacement.length)
                    piece = {'kind': 'filler', 'length': int(replacement.length)}
                elif isinstance(replacement, SourceRef):
                    self._validate_source(replacement)
                    piece = {'kind': 'source', 'mob_id': str(replacement.mob_id),
                             'track': int(replacement.track),
                             'start': int(replacement.start),
                             'length': int(replacement.length)}
                else:
                    raise EditError('未知的替换内容：%r' % (replacement,))
                pid = max(st.pieces, default=0) + 1
                new_pieces[pid] = piece
                repl_atoms = [(pid, 0, piece['length'])]
            prefix, _, suffix = model.cut(atoms, start, end)
            new_track = prefix + repl_atoms + suffix
            rev = st.current + 1
            rec = {'op': 'edit', 'rev': rev,
                   'pieces': {str(k): v for k, v in new_pieces.items()},
                   'track': [list(a) for a in new_track]}
            return rec, rev
        return self._mutate(build)

    def delete(self, start, end):
        """删掉当前稿的 [start, end)，后面的内容前移。"""
        return self.replace(start, end, None)

    def insert(self, pos, replacement):
        """在 pos 处插入一段空白或源录音。"""
        return self.replace(pos, pos, replacement)

    # ------------------------------------------------------------ 意见

    def _build_comment(self, st, rev, sheet, start, end, text):
        self._require_queryable(st, rev)
        tlen = model.track_length(st.tracks[rev])
        if not (0 <= start < end <= tlen):
            raise CommentError('区间 [%s, %s) 超出修订 %d 的轨道长度 %d'
                               % (start, end, rev, tlen))
        spans = model.spans_for_range(st.tracks[rev], start, end)
        cid = st.next_comment
        rec = {'op': 'comment', 'id': cid, 'rev': rev, 'sheet': sheet,
               'start': int(start), 'end': int(end), 'text': text,
               'pieces': [[p, o, l] for p, o, l in spans]}
        return rec, cid

    def add_comment(self, rev, start, end, text):
        """凭一个仍可查的修订号，在该稿的 [start, end) 登记文字意见。"""
        return self._mutate(lambda st: self._build_comment(st, rev, None,
                                                           start, end, text))

    def comments(self):
        """当前稿上的全部意见（CommentView 列表，含原修订、原区间、现位置）。"""
        st = self._st
        atoms = st.tracks[st.current]
        out = []
        for c in st.comments:
            positions = model.locate([tuple(p) for p in c['pieces']], atoms)
            out.append(CommentView(
                id=c['id'], rev=c['rev'], start=c['start'], end=c['end'],
                text=c['text'], sheet=c['sheet'],
                positions=tuple(positions), removed=not positions))
        return out

    # ------------------------------------------------------------ 审片单

    def checkout(self, rev=None):
        """领取一张固定版本的审片单（默认当前稿），返回审片单号。

        审片单在主动归还前有效，跨进程关闭和重开仍能看原稿及交意见。
        """
        def build(st):
            r = st.current if rev is None else rev
            self._require_queryable(st, r)
            sid = st.next_sheet
            rec = {'op': 'checkout', 'sheet': sid, 'rev': r}
            return rec, sid
        return self._mutate(build)

    def return_sheet(self, sheet_id):
        """主动归还审片单；归还后该单失效。"""
        def build(st):
            sh = st.sheets.get(sheet_id)
            if sh is None:
                raise SheetError('审片单不存在：%s' % (sheet_id,))
            if sh['returned']:
                raise SheetError('审片单已归还：%s' % (sheet_id,))
            rec = {'op': 'return', 'sheet': int(sheet_id)}
            return rec, None
        return self._mutate(build)

    def sheets(self):
        """所有仍有效的审片单（SheetView 列表）。"""
        st = self._st
        return [SheetView(sid, sh['rev']) for sid, sh in sorted(st.sheets.items())
                if not sh['returned']]

    def sheet_revision(self, sheet_id):
        """审片单钉住的修订号。"""
        sh = self._st.sheets.get(sheet_id)
        if sh is None:
            raise SheetError('审片单不存在：%s' % (sheet_id,))
        return sh['rev']

    def sheet_comment(self, sheet_id, start, end, text):
        """凭有效审片单，在其钉住稿件的 [start, end) 补交文字意见。

        意见按领取时圈选的内容定位到当前稿，与领单时就交同一条意见一致。
        """
        def build(st):
            sh = st.sheets.get(sheet_id)
            if sh is None:
                raise SheetError('审片单不存在：%s' % (sheet_id,))
            if sh['returned']:
                raise SheetError('审片单已归还：%s' % (sheet_id,))
            return self._build_comment(st, sh['rev'], int(sheet_id),
                                       start, end, text)
        return self._mutate(build)

    # ------------------------------------------------------------ 归并

    def squash(self, upto):
        """归并截至 upto（含）的历史。

        归并后当前稿和有效审片单钉住的稿件仍可查，被归并的其他旧修订
        不能再直接查阅；已有意见照常定位。归并是单条原子记录，归并后
        可立即继续从有效审片单交意见、确认新编辑。
        """
        def build(st):
            if not (0 <= upto <= st.current):
                raise SquashError('归并修订号 %s 不在 [0, %d] 内' % (upto, st.current))
            if upto <= st.squash_upto:
                raise SquashError('历史已归并到修订 %d' % st.squash_upto)
            rec = {'op': 'squash', 'upto': int(upto)}
            return rec, None
        return self._mutate(build)

    # ------------------------------------------------------------ 另存

    def save_aaf(self, out_path):
        """把当前稿另存为普通 AAF：该轨为修改后的内容，其他对象与媒体字节保留。"""
        st = self._st
        atoms = st.tracks[st.current]
        components = []
        for pid, off, ln in model.merge_atoms_for_export(atoms):
            p = st.pieces[pid]
            if p['kind'] == 'filler':
                components.append({'kind': 'filler', 'length': ln})
            else:
                components.append({'kind': 'source', 'mob_id': p['mob_id'],
                                   'track': p['track'], 'start': p['start'] + off,
                                   'length': ln})
        aafio.write_track(self._original, out_path, self._meta, components)
        return out_path
