# -*- coding: utf-8 -*-
"""AAF 读写层：用 pyaaf2 读取指定合成的一条声音轨，并把修改后的轨写回。

只依赖 pyaaf2；若未安装，则回退到本仓库的 src/ 目录。
"""

import os
import shutil
import sys

from .errors import WorkspaceError
from .model import SAMPLE_RATE


def _import_aaf2():
    try:
        import aaf2
        return aaf2
    except ImportError:
        pass
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src')
    if os.path.isdir(src) and src not in sys.path:
        sys.path.insert(0, src)
    import aaf2
    return aaf2


aaf2 = _import_aaf2()


# ---------------------------------------------------------------- 读取

def _media_kind_of(obj):
    try:
        mk = obj.media_kind
    except Exception:
        return None
    if mk is None:
        return None
    return str(mk).lower()


def _is_sound_timeline(slot):
    return (isinstance(slot, aaf2.mobslots.TimelineMobSlot)
            and _media_kind_of(slot) == 'sound')


def _find_composition(f, name=None, mob_id=None):
    comps = [m for m in f.content.mobs if isinstance(m, aaf2.mobs.CompositionMob)]
    if mob_id is not None:
        for m in comps:
            if str(m.mob_id) == str(mob_id):
                return m
        raise WorkspaceError('AAF 中没有 MobID 为 %s 的合成' % mob_id)
    if name is not None:
        matches = [m for m in comps if m.name == name]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise WorkspaceError('AAF 中没有名为 %r 的合成' % name)
        raise WorkspaceError('AAF 中有多个名为 %r 的合成' % name)
    if len(comps) == 1:
        return comps[0]
    raise WorkspaceError('AAF 中有 %d 个合成，需指定 composition 或 composition_mob_id'
                         % len(comps))


def _check_target_slot(slot):
    if slot.edit_rate != SAMPLE_RATE:
        raise WorkspaceError('目标轨编辑率 %s，不是每秒 %d 个采样位置'
                             % (slot.edit_rate, SAMPLE_RATE))
    if int(slot.origin) != 0:
        raise WorkspaceError('目标轨原点不为零：%s' % slot.origin)


def _read_components(segment):
    """把槽的 segment 展开为组分描述列表（顺接的空白与源片段）。"""
    if isinstance(segment, aaf2.components.Sequence):
        comps = list(segment.components)
    else:
        comps = [segment]
    out = []
    for c in comps:
        if isinstance(c, aaf2.components.SourceClip):
            length, start = int(c.length), int(c.start)
            if length < 0 or start < 0:
                raise WorkspaceError('源片段含有负的长度或起点')
            spec = {'kind': 'source', 'mob_id': str(c.mob_id), 'track': int(c.slot_id),
                    'start': start, 'length': length}
        elif isinstance(c, aaf2.components.Filler):
            length = int(c.length)
            if length < 0:
                raise WorkspaceError('空白段含有负的长度')
            spec = {'kind': 'filler', 'length': length}
        else:
            raise WorkspaceError('不支持的轨道组分类型：%s' % type(c).__name__)
        if spec['length'] > 0:
            out.append(spec)
    return out


def load_track(path, composition_name=None, composition_mob_id=None,
               slot_id=None, track_index=1):
    """读取指定合成的一条声音轨。

    返回 (info, components)：info 供以后重新定位该轨；components 是顺接的
    组分描述列表（空白或源片段，含 MobID、源轨号、起点、长度）。
    """
    f = aaf2.open(path, 'r')
    try:
        comp = _find_composition(f, composition_name, composition_mob_id)
        if slot_id is not None:
            slot = None
            for s in comp.slots:
                if int(s.slot_id) == int(slot_id):
                    slot = s
                    break
            if slot is None:
                raise WorkspaceError('合成中没有槽号 %s 的轨' % (slot_id,))
            if not _is_sound_timeline(slot):
                raise WorkspaceError('槽号 %s 不是声音时间轨' % (slot_id,))
        else:
            slots = [s for s in comp.slots if _is_sound_timeline(s)]
            if not 1 <= track_index <= len(slots):
                raise WorkspaceError('合成中没有第 %d 条声音轨（共 %d 条）'
                                     % (track_index, len(slots)))
            slot = slots[track_index - 1]
        _check_target_slot(slot)
        info = {'composition_mob_id': str(comp.mob_id),
                'composition_name': comp.name,
                'slot_id': int(slot.slot_id)}
        return info, _read_components(slot.segment)
    finally:
        f.close()


def _slot_catalog_entry(slot):
    entry = {'length': None, 'edit_rate': None, 'media_kind': None, 'origin': 0}
    try:
        entry['length'] = int(slot.length)
    except Exception:
        pass
    try:
        entry['edit_rate'] = float(slot.edit_rate)
    except Exception:
        pass
    try:
        entry['origin'] = int(slot.origin)
    except Exception:
        pass
    entry['media_kind'] = _media_kind_of(slot)
    return entry


def build_catalog(path):
    """建立 {MobID 字符串: {源轨号: 槽信息}} 目录，用于校验编辑的源录音参数。"""
    f = aaf2.open(path, 'r')
    try:
        catalog = {}
        for m in f.content.mobs:
            slots = {}
            for s in m.slots:
                slots[int(s.slot_id)] = _slot_catalog_entry(s)
            catalog[str(m.mob_id)] = slots
        return catalog
    finally:
        f.close()


# ---------------------------------------------------------------- 写回

def _find_mob(f, mob_id):
    for m in f.content.mobs:
        if str(m.mob_id) == str(mob_id):
            return m
    raise WorkspaceError('AAF 中没有 MobID 为 %s 的底稿' % mob_id)


def _build_segment(f, components):
    made = []
    for spec in components:
        if spec['kind'] == 'filler':
            c = f.create.Filler(media_kind='sound')
            c.length = int(spec['length'])
        else:
            mob = _find_mob(f, spec['mob_id'])
            c = mob.create_source_clip(slot_id=int(spec['track']),
                                       start=int(spec['start']),
                                       length=int(spec['length']))
        made.append(c)
    if len(made) == 1:
        return made[0]
    seq = f.create.Sequence(media_kind='sound')
    seq['Components'].value = []
    for c in made:
        seq.components.append(c)
    return seq


def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_track(src_aaf, dst_aaf, info, components):
    """把 src_aaf 原样复制到 dst_aaf，仅把指定轨替换为 components。

    其他对象与媒体字节保持不变。先写临时文件再原子改名，
    中途崩溃不会留下半个目标文件。
    """
    tmp = '%s.tmp%d' % (dst_aaf, os.getpid())
    try:
        shutil.copyfile(src_aaf, tmp)
        f = aaf2.open(tmp, 'r+')
        try:
            comp = _find_composition(f, mob_id=info['composition_mob_id'])
            slot = comp.slot_at(int(info['slot_id']))
            slot.segment = _build_segment(f, components)
            f.save()
        finally:
            f.close()
        os.replace(tmp, dst_aaf)
        _fsync_dir(os.path.dirname(os.path.abspath(dst_aaf)))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
