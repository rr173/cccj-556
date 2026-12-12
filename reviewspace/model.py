# -*- coding: utf-8 -*-
"""轨道内容模型与意见定位的纯逻辑（无 I/O）。

核心概念
--------
piece（内容件）：一段被引入轨道的不可变内容。初始载入时每个组分一个 piece；
每次编辑插入的空白或源录音都是新的 piece。piece 永不修改，只被引用。

atom（轨道原子）：``(piece_id, offset, length)``，表示 piece 中从 offset 开始、
长度为 length 的一段出现在轨道上。一条轨道 = atom 序列，轨道位置由顺序累加得到。

意见不记录轨道位置，而是记录它圈选时覆盖的 piece 区间列表
``[(piece_id, offset, length), ...]``。之后无论轨道如何切分、合并、移动，
只要在某个修订的 atom 序列里找到相同 piece 的重叠部分，就能把意见定位过去。
新插入的片段是新的 piece，因此绝不会落入既有意见的范围。
"""

from collections import namedtuple

#: 目标轨与源轨统一使用每秒 48,000 个采样位置，原点为零。
SAMPLE_RATE = 48000

#: 编辑时指定的替换内容：一段空白。
Filler = namedtuple('Filler', ['length'])

#: 编辑时指定的替换内容：一段来自底稿的源录音。
#: mob_id 为底稿 MobID 字符串，track 为源轨号（源 mob 的 slot id），
#: start/length 以每秒 48,000 采样位置计。
SourceRef = namedtuple('SourceRef', ['mob_id', 'track', 'start', 'length'])

#: 轨道上一个片段：kind 为 'filler' 或 'source'；start/length 是轨道区间
#: [start, start+length)；source 为 None（空白）或 SourceSpan。
TrackSegment = namedtuple('TrackSegment', ['kind', 'start', 'length', 'source'])

#: 片段对应的源位置：源录音的 [start, start+片段length)。
SourceSpan = namedtuple('SourceSpan', ['mob_id', 'track', 'start'])

#: 查看当前稿时一条意见的展示：原修订、原区间 [start, end)、当前稿上仍保留的
#: 所有位置 positions（已合并相邻区间）；positions 为空时 removed 为 True，
#: 表示所圈内容已从当前稿移除。
CommentView = namedtuple('CommentView', [
    'id', 'rev', 'start', 'end', 'text', 'sheet', 'positions', 'removed'])

#: 一张仍有效的审片单：单号与钉住的修订号。
SheetView = namedtuple('SheetView', ['id', 'rev'])


def track_length(atoms):
    """轨道总长（采样位置数）。"""
    return sum(a[2] for a in atoms)


def cut(atoms, start, end):
    """把轨道在 [start, end) 处切成 (前段, 中段, 后段) 三个 atom 序列。

    边界处的 atom 被切开，切开后的两部分仍属于同一 piece。
    """
    prefix, middle, suffix = [], [], []
    pos = 0
    for pid, off, ln in atoms:
        a, b = pos, pos + ln
        pos = b
        if ln <= 0:
            continue
        if a < start:
            l = min(b, start) - a
            if l > 0:
                prefix.append((pid, off, l))
        lo, hi = max(a, start), min(b, end)
        if lo < hi:
            middle.append((pid, off + (lo - a), hi - lo))
        if b > end:
            l = b - max(a, end)
            if l > 0:
                suffix.append((pid, off + (max(a, end) - a), l))
    return prefix, middle, suffix


def spans_for_range(atoms, start, end):
    """轨道区间 [start, end) 覆盖的 piece 区间列表 [(pid, offset, length)]。"""
    _, middle, _ = cut(atoms, start, end)
    return middle


def merge_ranges(ranges):
    """合并重叠或首尾相接的区间，使结果与切分/合并方式无关。"""
    out = []
    for s, e in sorted(ranges):
        if out and s <= out[-1][1]:
            if e > out[-1][1]:
                out[-1] = (out[-1][0], e)
        else:
            out.append((s, e))
    return out


def locate(piece_spans, atoms):
    """把一组 piece 区间定位到给定 atom 序列上，返回轨道区间列表（已合并）。"""
    by_piece = {}
    for pid, off, ln in piece_spans:
        by_piece.setdefault(pid, []).append((off, off + ln))
    out = []
    pos = 0
    for pid, aoff, alen in atoms:
        spans = by_piece.get(pid)
        if spans:
            for s, e in spans:
                lo, hi = max(s, aoff), min(e, aoff + alen)
                if lo < hi:
                    out.append((pos + (lo - aoff), pos + (hi - aoff)))
        pos += alen
    return merge_ranges(out)


def segments(atoms, pieces):
    """把 atom 序列展开为 TrackSegment 列表（含轨道位置与源位置）。"""
    out = []
    pos = 0
    for pid, off, ln in atoms:
        p = pieces[pid]
        source = None
        if p['kind'] == 'source':
            source = SourceSpan(p['mob_id'], p['track'], p['start'] + off)
        out.append(TrackSegment(p['kind'], pos, ln, source))
        pos += ln
    return out


def merge_atoms_for_export(atoms):
    """导出 AAF 前，把同一 piece 中相邻且偏移连续的 atom 合并成一个组分。

    这只是写出形式上的合并，不改变任何 piece 归属，因此不影响意见定位。
    """
    out = []
    for pid, off, ln in atoms:
        if out and out[-1][0] == pid and out[-1][1] + out[-1][2] == off:
            out[-1] = (pid, out[-1][1], out[-1][2] + ln)
        else:
            out.append((pid, off, ln))
    return out
