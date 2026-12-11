"""
Export selected audio tracks from a (possibly damaged) AAF file into a new,
self-contained AAF file, and report missing source samples.

This module is meant for post-production recovery work.  An AAF recovered
from a failed disk may still have readable metadata (the CFB directory and
the sector allocation tables) while part of the embedded audio essence is
physically missing from the end of the file.  When pyaaf2 reads such a
file it pads short reads with zeros, so lost recordings become
indistinguishable from intentional silence.

:func:`export_audio_tracks` copies a frame range of selected composition
tracks into a fresh AAF file that no longer depends on the damaged one,
and returns a report of exactly which source samples could not be read,
so the reviewer knows what has to be re-recorded / re-delivered.

Assumed layout of the recovered files:

* the composition mob's sound tracks run at 25 frames per second,
* intermediate (master mob) tracks and the source mob ("tape") tracks run
  at 48000 samples per second,
* composition and intermediate tracks are sequences of
  :class:`aaf2.components.SourceClip` and :class:`aaf2.components.Filler`
  (or a single such segment),
* the tape's essence is embedded mono 16 bit little endian PCM stored in a
  regular (non-mini) CFB stream,
* a ``SourceClip``'s ``start`` is expressed in the edit units of the
  referenced mob slot, its ``length`` in the units of the containing slot,
  and every slot's origin is zero.
"""

from __future__ import (
    unicode_literals,
    absolute_import,
    print_function,
    division,
    )

import operator
import os
import tempfile
from fractions import Fraction

from . import cfb as cfb_module
from .components import Filler, Sequence, SourceClip
from .essence import PCMDescriptor
from .exceptions import AAFError
from .file import AAFFile
from .mobid import MobID
from .mobs import SourceMob
from .mobslots import TimelineMobSlot

__all__ = [
    'AAFExtractError',
    'export_audio_tracks',
    'FRAMES_PER_SECOND',
    'SAMPLES_PER_SECOND',
    'SAMPLES_PER_FRAME',
]

#: frame rate of the composition tracks
FRAMES_PER_SECOND = 25

#: sample rate of intermediate tracks, the tape tracks and the exported file
SAMPLES_PER_SECOND = 48000

#: audio samples per composition frame (1920 exactly)
SAMPLES_PER_FRAME = SAMPLES_PER_SECOND // FRAMES_PER_SECOND

#: bytes per PCM sample (mono, 16 bit)
BYTES_PER_SAMPLE = 2


class AAFExtractError(AAFError):
    """
    Raised when the requested tracks cannot be delivered.

    The target path is left untouched and the source file is never
    modified, so the caller can safely go on and process the next AAF
    file in the same process.
    """


def _exact_int(value, what):
    """Return *value* as an int, raising :class:`AAFExtractError` if the
    exact rational is not a whole number."""
    if value.denominator != 1:
        raise AAFExtractError("non-integral sample position in %s" % what)
    return int(value)


def _track_number_of(slot):
    """The track number of a mob slot: its ``PhysicalTrackNumber`` when
    set, otherwise its ``SlotID``."""
    if 'PhysicalTrackNumber' in slot:
        value = slot['PhysicalTrackNumber'].value
        if value is not None:
            return int(value)
    return slot.slot_id


def _physical_track_number(slot):
    if 'PhysicalTrackNumber' in slot:
        return slot['PhysicalTrackNumber'].value
    return None


class _EssenceRun(object):
    """One contiguous piece of a product track that comes from a tape."""
    __slots__ = ('mob', 'slot_id', 'src_start', 'product_pos', 'length')

    def __init__(self, mob, slot_id, src_start, product_pos, length):
        self.mob = mob                # source (tape) mob
        self.slot_id = slot_id        # slot id within the tape mob
        self.src_start = src_start    # first sample in the tape
        self.product_pos = product_pos  # first sample in the product track
        self.length = length          # number of samples


class _TrackPlan(object):
    """Everything needed to build one exported track."""
    __slots__ = ('track_number', 'slot_id', 'physical_track_number',
                 'name', 'runs', 'n_frames', 'n_samples')

    def __init__(self, track_number, slot_id, physical_track_number,
                 name, runs, n_frames, n_samples):
        self.track_number = track_number
        self.slot_id = slot_id
        self.physical_track_number = physical_track_number
        self.name = name
        self.runs = runs
        self.n_frames = n_frames
        self.n_samples = n_samples


class _Resolver(object):
    """Walks composition -> intermediate -> tape mob references and turns
    the selected frame range into a list of :class:`_EssenceRun`."""

    def __init__(self, aaf_file):
        self.file = aaf_file

    def find_sound_slot(self, comp, track_number):
        """Return the composition's sound slot carrying *track_number*."""
        available = []
        match = None
        for slot in comp.slots:
            if not isinstance(slot, TimelineMobSlot):
                continue
            kind = slot.media_kind
            if kind is None or kind.lower() != 'sound':
                continue
            number = _track_number_of(slot)
            available.append(number)
            if number == track_number and match is None:
                match = slot
        if match is None:
            raise AAFExtractError(
                "sound track %r not found in composition mob %s "
                "(available sound tracks: %s)"
                % (track_number, comp.mob_id, sorted(available)))
        return match

    def plan_track(self, comp, slot, track_number, start_frame, n_frames,
                   n_samples):
        """Resolve one selected track into an :class:`_TrackPlan`."""
        end_frame = start_frame + n_frames
        slot_length = slot.length
        if end_frame > slot_length:
            raise AAFExtractError(
                "selection [%d, %d) exceeds track %d of composition mob %s "
                "(track length is %d frames)"
                % (start_frame, end_frame, track_number, comp.mob_id,
                   slot_length))
        rate = Fraction(slot.edit_rate)
        if rate != FRAMES_PER_SECOND:
            raise AAFExtractError(
                "track %d of composition mob %s runs at %s fps, "
                "expected %d"
                % (track_number, comp.mob_id, rate, FRAMES_PER_SECOND))
        runs = []
        stack = [(comp.mob_id, slot.slot_id)]
        self.resolve_slot(comp, slot, start_frame, n_frames, 0, runs, stack)
        return _TrackPlan(track_number=track_number,
                          slot_id=slot.slot_id,
                          physical_track_number=_physical_track_number(slot),
                          name=slot.name,
                          runs=runs,
                          n_frames=n_frames,
                          n_samples=n_samples)

    def resolve_slot(self, mob, slot, start, length, product_pos, runs,
                     stack):
        """
        Walk ``slot`` of ``mob`` over the slot-unit range
        ``[start, start + length)`` and append an :class:`_EssenceRun` to
        ``runs`` for every piece that maps to tape essence.  Silence
        (filler) produces no run; the product buffer is pre-zeroed.
        ``product_pos`` is the product sample index that corresponds to
        ``start``.  ``stack`` holds the ``(mob_id, slot_id)`` pairs of the
        slots currently being resolved and is used for cycle detection.
        """
        rate = Fraction(slot.edit_rate)
        if rate <= 0:
            raise AAFExtractError(
                "mob %s slot %s has invalid edit rate %s"
                % (mob.mob_id, slot.slot_id, rate))
        to_product = Fraction(SAMPLES_PER_SECOND, 1) / rate
        where = "mob %s slot %s" % (mob.mob_id, slot.slot_id)

        segment = slot.segment
        if segment is None:
            raise AAFExtractError("%s has no segment" % where)
        if isinstance(segment, Sequence):
            components = list(segment.components)
        else:
            components = [segment]

        end = start + length
        pos = 0
        for index, comp in enumerate(components):
            comp_start = pos
            comp_end = pos + comp.length
            pos = comp_end
            o0 = max(comp_start, start)
            o1 = min(comp_end, end)
            if o0 >= o1:
                continue
            p_off = product_pos + _exact_int((o0 - start) * to_product, where)
            n_samples = _exact_int((o1 - o0) * to_product, where)

            if isinstance(comp, Filler):
                continue  # intentional silence: product buffer stays zero
            if not isinstance(comp, SourceClip):
                raise AAFExtractError(
                    "%s component %d: unsupported segment type %s"
                    % (where, index, type(comp).__name__))

            ref_mob_id = comp.mob_id
            if ref_mob_id is None or ref_mob_id.int == 0:
                # Null source reference: the bottom of the chain, the media
                # is the essence of the mob this slot belongs to.
                if not isinstance(mob, SourceMob):
                    raise AAFExtractError(
                        "%s component %d: null source clip in a mob "
                        "that is not a source mob" % (where, index))
                if rate != SAMPLES_PER_SECOND:
                    raise AAFExtractError(
                        "%s runs at %s samples per second, expected %d"
                        % (where, rate, SAMPLES_PER_SECOND))
                src_start = comp.start + (o0 - comp_start)
                runs.append(_EssenceRun(mob, slot.slot_id, src_start,
                                        p_off, n_samples))
                continue

            ref_mob = self.file.content.mobs.get(ref_mob_id, None)
            if ref_mob is None:
                raise AAFExtractError(
                    "%s component %d references unknown mob %s"
                    % (where, index, ref_mob_id))
            try:
                ref_slot = ref_mob.slot_at(comp.slot_id)
            except IndexError:
                raise AAFExtractError(
                    "%s component %d references missing slot %d of mob %s"
                    % (where, index, comp.slot_id, ref_mob_id))
            if not isinstance(ref_slot, TimelineMobSlot):
                raise AAFExtractError(
                    "%s component %d references a non-timeline slot %d of "
                    "mob %s" % (where, index, comp.slot_id, ref_mob_id))

            key = (ref_mob_id, ref_slot.slot_id)
            if key in stack:
                chain = " -> ".join(
                    ["mob %s slot %s" % (m, s) for m, s in stack + [key]])
                raise AAFExtractError(
                    "reference cycle detected: %s" % chain)

            ref_rate = Fraction(ref_slot.edit_rate)
            scale = ref_rate / rate
            r_start = Fraction(comp.start) + (o0 - comp_start) * scale
            r_len = (o1 - o0) * scale
            ref_length = ref_slot.length
            if r_start < 0 or r_start + r_len > ref_length:
                raise AAFExtractError(
                    "clip out of range: %s component %d uses [%s, %s) of "
                    "mob %s slot %s which is %s units long"
                    % (where, index, r_start, r_start + r_len, ref_mob_id,
                       ref_slot.slot_id, ref_length))
            r_start = _exact_int(r_start, where)
            r_len = _exact_int(r_len, where)

            stack.append(key)
            try:
                self.resolve_slot(ref_mob, ref_slot, r_start, r_len,
                                  p_off, runs, stack)
            finally:
                stack.pop()


class _Tape(object):
    """Sector-level access to one tape's embedded PCM stream."""
    __slots__ = ('cfb', 'mob', 'stream_path', 'chain', 'byte_size',
                 'sector_size', 'file_size')

    def __init__(self, cfb, mob, stream_path, chain, byte_size, file_size):
        self.cfb = cfb
        self.mob = mob
        self.stream_path = stream_path
        self.chain = chain
        self.byte_size = byte_size
        self.sector_size = cfb.sector_size
        self.file_size = file_size

    @property
    def mob_id(self):
        return self.mob.mob_id

    def check_range(self, src_start, length):
        """Raise unless samples ``[src_start, src_start + length)`` can be
        located through the allocation table."""
        need = (src_start + length) * BYTES_PER_SAMPLE
        if src_start < 0 or need > self.byte_size:
            raise AAFExtractError(
                "source mob %s: samples [%d, %d) are not covered by "
                "essence stream %s (%d bytes)"
                % (self.mob_id, src_start, src_start + length,
                   self.stream_path, self.byte_size))
        sectors = (need + self.sector_size - 1) // self.sector_size
        if sectors > len(self.chain):
            raise AAFExtractError(
                "source mob %s: allocation of essence stream %s ends "
                "after %d sectors but %d are needed; the allocation "
                "table is damaged"
                % (self.mob_id, self.stream_path, len(self.chain), sectors))

    def read_into(self, src_start, length, out_buf, out_off):
        """
        Copy the fully readable samples of ``[src_start, src_start+length)``
        into ``out_buf`` at sample offset ``out_off``.  Samples whose bytes
        lie outside the physical end of the file are left at zero.

        Returns a list of ``(start, end)`` missing sample ranges in tape
        sample coordinates (adjacent ranges already merged).
        """
        sector_size = self.sector_size
        f = self.cfb.f
        byte_lo = src_start * BYTES_PER_SAMPLE
        byte_hi = byte_lo + length * BYTES_PER_SAMPLE
        first_sector = byte_lo // sector_size
        last_sector = (byte_hi - 1) // sector_size
        # out byte offset = base + stream byte offset
        base = out_off * BYTES_PER_SAMPLE - byte_lo

        missing = []
        m_open = None
        m_end = None
        for index in range(first_sector, last_sector + 1):
            sid = self.chain[index]
            sector_lo = index * sector_size
            lo = max(byte_lo, sector_lo)
            hi = min(byte_hi, sector_lo + sector_size)
            phys = (sid + 1) * sector_size
            present = self.file_size - phys
            if present < 0:
                present = 0
            elif present > sector_size:
                present = sector_size
            # copy whole, fully present samples only
            copy_end = min(hi, sector_lo + present) & ~1
            if copy_end > lo:
                f.seek(phys + (lo - sector_lo))
                data = f.read(copy_end - lo)
                got = len(data) & ~1
                if got:
                    start = base + lo
                    out_buf[start:start + got] = data[:got]
                if got < copy_end - lo:
                    # physical read came back short: treat rest as missing
                    copy_end = lo + got
            else:
                copy_end = lo

            ms = copy_end // 2
            me = hi // 2
            if ms < me:
                if m_open is None:
                    m_open, m_end = ms, me
                elif ms == m_end:
                    m_end = me
                else:
                    missing.append((m_open, m_end))
                    m_open, m_end = ms, me
        if m_open is not None:
            missing.append((m_open, m_end))
        return missing


class _TapeCache(object):
    """Opens and validates tape essence streams, once per tape mob."""

    def __init__(self, aaf_file):
        self.cfb = aaf_file.cfb
        self.file_size = os.fstat(self.cfb.f.fileno()).st_size
        self.tapes = {}

    def get(self, mob):
        key = mob.mob_id
        tape = self.tapes.get(key)
        if tape is None:
            tape = self._open(mob)
            self.tapes[key] = tape
        return tape

    def _open(self, mob):
        descriptor = mob.descriptor
        if not isinstance(descriptor, PCMDescriptor):
            raise AAFExtractError(
                "source mob %s has no embedded PCM essence descriptor"
                % mob.mob_id)
        if (descriptor['Channels'].value != 1 or
                descriptor['QuantizationBits'].value != 16):
            raise AAFExtractError(
                "source mob %s: essence is not mono 16 bit PCM"
                % mob.mob_id)
        sample_rate = descriptor['SampleRate'].value
        if sample_rate is None or Fraction(sample_rate) != SAMPLES_PER_SECOND:
            raise AAFExtractError(
                "source mob %s: essence sample rate is %s, expected %d"
                % (mob.mob_id, sample_rate, SAMPLES_PER_SECOND))

        essence = mob.essence
        if essence is None:
            raise AAFExtractError(
                "source mob %s has no essence data" % mob.mob_id)
        try:
            stream = essence.open('r')
        except Exception as exc:
            raise AAFExtractError(
                "source mob %s: cannot locate essence stream: %s"
                % (mob.mob_id, exc))
        if stream.is_mini_stream():
            raise AAFExtractError(
                "source mob %s: essence stream %s is not stored as a "
                "regular CFB stream" % (mob.mob_id, stream.dir.path()))
        chain = list(stream.fat_chain)
        for index, sid in enumerate(chain):
            if sid > cfb_module.MAXREGSECT:
                raise AAFExtractError(
                    "source mob %s: invalid sector id 0x%08X at position "
                    "%d of essence stream %s; the allocation table is "
                    "damaged"
                    % (mob.mob_id, sid, index, stream.dir.path()))
        return _Tape(self.cfb, mob, stream.dir.path(), chain,
                     stream.dir.byte_size, self.file_size)


def _extract_pcm(plan, tapes):
    """
    Build the PCM data for one track.  Returns ``(pcm, usages)`` where
    ``pcm`` is a ``bytearray`` of 16 bit little endian samples and
    ``usages`` is a list of missing-sample usage dicts.
    """
    pcm = bytearray(plan.n_samples * BYTES_PER_SAMPLE)
    usages = []
    for run in plan.runs:
        tape = tapes.get(run.mob)
        for m_start, m_end in tape.read_into(
                run.src_start, run.length, pcm, run.product_pos):
            usages.append({
                'mob_id': tape.mob_id,
                'slot_id': run.slot_id,
                'track': plan.track_number,
                'source': (m_start, m_end),
                'product': (run.product_pos + (m_start - run.src_start),
                            run.product_pos + (m_end - run.src_start)),
            })
    return pcm, usages


def _merge_intervals(intervals):
    """Merge overlapping or adjacent ``(start, end)`` intervals."""
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _build_missing_report(usages):
    """
    Turn per-run missing-sample usages into the delivered report: one entry
    per (tape mob id, source track) and merged missing range.
    """
    groups = {}
    for usage in usages:
        key = (usage['mob_id'], usage['slot_id'])
        groups.setdefault(key, []).append(usage)

    report = []
    for (mob_id, slot_id), group in groups.items():
        # merge usages that are contiguous in the same product track:
        # group by track and constant product-minus-source offset, then
        # merge ranges whose source samples touch or overlap
        by_track_delta = {}
        for usage in group:
            delta = usage['product'][0] - usage['source'][0]
            key = (usage['track'], delta)
            by_track_delta.setdefault(key, []).append(usage)
        merged_usages = []
        for (track, delta), usages_for_delta in by_track_delta.items():
            usages_for_delta.sort(key=lambda u: u['source'][0])
            current = None
            for usage in usages_for_delta:
                if current is not None and usage['source'][0] <= current['source'][1]:
                    end = max(current['source'][1], usage['source'][1])
                    current['source'] = (current['source'][0], end)
                    current['product'] = (current['product'][0],
                                          current['product'][0] + end - current['source'][0])
                else:
                    if current is not None:
                        merged_usages.append(current)
                    current = dict(usage)
            if current is not None:
                merged_usages.append(current)

        # merge adjacent or overlapping missing ranges of this source,
        # no matter which product track uses them
        for r_start, r_end in _merge_intervals(
                [u['source'] for u in merged_usages]):
            entry_usages = [u for u in merged_usages
                            if u['source'][0] >= r_start
                            and u['source'][1] <= r_end]
            entry_usages.sort(key=lambda u: (u['source'][0], u['track']))
            report.append({
                'mob_id': mob_id,
                'slot_id': slot_id,
                'range': (r_start, r_end),
                'usages': [{'track': u['track'],
                            'source': u['source'],
                            'product': u['product']}
                           for u in entry_usages],
            })

    report.sort(key=lambda e: (str(e['mob_id']), e['slot_id'],
                               e['range'][0]))
    return report


def _write_track(out, comp, plan, pcm):
    """Append one exported track (source mob + master mob + composition
    slot) to the output file."""
    n_samples = plan.n_samples

    source_mob = out.create.SourceMob()
    source_mob.name = "Track %d.PHYS" % plan.track_number
    out.content.mobs.append(source_mob)

    essence, source_slot = source_mob.create_essence(
        edit_rate=SAMPLES_PER_SECOND, media_kind='sound')

    descriptor = out.create.PCMDescriptor()
    source_mob.descriptor = descriptor
    descriptor['Channels'].value = 1
    descriptor['BlockAlign'].value = BYTES_PER_SAMPLE
    descriptor['SampleRate'].value = SAMPLES_PER_SECOND
    descriptor['AverageBPS'].value = SAMPLES_PER_SECOND * BYTES_PER_SAMPLE
    descriptor['QuantizationBits'].value = 16
    descriptor['AudioSamplingRate'].value = SAMPLES_PER_SECOND
    descriptor.length = n_samples
    source_slot.segment.length = n_samples

    stream = essence.open('w')
    stream.write(bytes(pcm))

    master_mob = out.create.MasterMob()
    master_mob.name = "Track %d" % plan.track_number
    out.content.mobs.append(master_mob)
    master_slot = master_mob.create_timeline_slot(edit_rate=SAMPLES_PER_SECOND)
    master_slot.segment = source_mob.create_source_clip(
        slot_id=source_slot.slot_id, start=0, length=n_samples,
        media_kind='sound')

    slot = comp.create_timeline_slot(edit_rate=FRAMES_PER_SECOND,
                                     slot_id=plan.slot_id)
    slot.segment = master_mob.create_source_clip(
        slot_id=master_slot.slot_id, start=0, length=plan.n_frames,
        media_kind='sound')
    slot.name = plan.name or ""
    if plan.physical_track_number is not None:
        slot['PhysicalTrackNumber'].value = plan.physical_track_number


def _check_mob_id(value):
    if isinstance(value, MobID):
        return value
    try:
        return MobID(str(value))
    except Exception as exc:
        raise AAFExtractError(
            "invalid composition mob id %r: %s" % (value, exc))


def _check_int(value, name):
    if isinstance(value, bool):
        raise AAFExtractError("%s must be an integer, got %r" % (name, value))
    try:
        return operator.index(value)
    except TypeError:
        raise AAFExtractError(
            "%s must be an integer, got %r" % (name, value))


def _check_track_numbers(track_numbers):
    if isinstance(track_numbers, int) and not isinstance(track_numbers, bool):
        track_numbers = [track_numbers]
    numbers = []
    try:
        for item in track_numbers:
            numbers.append(_check_int(item, "track number"))
    except TypeError:
        raise AAFExtractError(
            "track numbers must be integers, got %r" % (track_numbers,))
    if not numbers:
        raise AAFExtractError("no tracks selected")
    if len(set(numbers)) != len(numbers):
        raise AAFExtractError(
            "duplicate track numbers selected: %s" % (numbers,))
    return numbers


def _open_source(source_path):
    if not os.path.isfile(source_path):
        raise AAFExtractError("source file not found: %s" % source_path)
    try:
        return AAFFile(source_path, 'r')
    except Exception as exc:
        raise AAFExtractError(
            "cannot open %s: %s" % (source_path, exc)) from exc


def _find_composition_mob(aaf_file, mob_id):
    try:
        mob = aaf_file.content.mobs.get(mob_id, None)
    except Exception as exc:
        raise AAFExtractError(
            "cannot read mobs of source file: %s" % exc) from exc
    if mob is None:
        raise AAFExtractError(
            "composition mob %s not found in source file" % mob_id)
    return mob


def _temp_path_for(target_path):
    target_dir = os.path.dirname(os.path.abspath(target_path))
    if not os.path.isdir(target_dir):
        raise AAFExtractError(
            "target directory does not exist: %s" % target_dir)
    fd, tmp_path = tempfile.mkstemp(prefix='.aaf-extract-', suffix='.tmp',
                                    dir=target_dir)
    os.close(fd)
    return tmp_path


def _abort(aaf_file):
    """Close a file object without writing anything (best effort)."""
    try:
        aaf_file.is_open = False
    except Exception:
        pass
    try:
        if getattr(aaf_file, 'cfb', None) is not None:
            aaf_file.cfb.is_open = False
    except Exception:
        pass
    try:
        if getattr(aaf_file, 'f', None) is not None:
            aaf_file.f.close()
    except Exception:
        pass


def _close_quietly(aaf_file):
    try:
        aaf_file.close()
    except Exception:
        _abort(aaf_file)


def _remove_quietly(path):
    try:
        if path is not None and os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def export_audio_tracks(source_path, comp_mob_id, track_numbers,
                        start_frame, end_frame, target_path):
    """
    Export *track_numbers* of the composition *comp_mob_id* over the frame
    range ``[start_frame, end_frame)`` from *source_path* into a new
    self-contained AAF file at *target_path*.

    :param source_path: path of the (possibly damaged) source AAF file;
        it is opened read-only and never modified.
    :param comp_mob_id: mob id of the composition mob, either a
        :class:`aaf2.mobid.MobID` or its URN string representation.
    :param track_numbers: one track number or an iterable of track
        numbers.  A track number is a slot's ``PhysicalTrackNumber`` when
        set, otherwise its ``SlotID``.  The exported tracks keep these
        numbers and their relative order.
    :param start_frame: first frame of the selection (inclusive), at
        25 frames per second.
    :param end_frame: end of the selection (exclusive).
    :param target_path: where the new AAF file is written.  It is only
        touched on success: the file is first built next to the target
        and moved over it atomically, so a failed export leaves any
        previous target file unchanged.

    Every exported track starts at product frame zero (the selected start
    frame) and is ``end_frame - start_frame`` frames long.  Original
    silence stays silent, every fully readable sample keeps its value,
    and samples whose bytes lie beyond the physical end of the source
    file are delivered as silence in their original positions.

    :returns: the missing-sample report, a list of entries (one per
        original tape mob id, source track and merged missing range)::

            [{'mob_id':  MobID,          # mob id of the original tape
              'slot_id': int,            # source track (slot id in the tape)
              'range':   (start, end),   # missing source samples [start, end)
              'usages':  [{'track':   int,        # product track number
                           'source':  (start, end),  # affected source samples
                           'product': (start, end)}  # product samples
                          ...]},
             ...]

        Source samples are counted from the start of the original tape,
        product samples from the start of the exported track.  All ranges
        include their start and exclude their end.  Ranges that are
        adjacent or overlapping are merged per tape mob and source track,
        so every source sample appears in at most one entry range, while
        every affected product track and product range is listed in
        ``usages``.  Genuine zero samples and intentional silence are not
        reported.  The list is empty when nothing is missing.

    :raises AAFExtractError: if the file cannot be delivered: bad magic
        bytes, a composition mob or track that does not exist, a
        selection outside a track, a reference cycle, a clip that
        references media outside its source track, allocation tables too
        damaged to locate the tape essence, or an essence format that is
        not embedded mono 16 bit 48 kHz PCM in a regular CFB stream.
    """
    mob_id = _check_mob_id(comp_mob_id)
    track_numbers = _check_track_numbers(track_numbers)
    start_frame = _check_int(start_frame, "start_frame")
    end_frame = _check_int(end_frame, "end_frame")
    if start_frame < 0:
        raise AAFExtractError(
            "start_frame must not be negative, got %d" % start_frame)
    if end_frame <= start_frame:
        raise AAFExtractError(
            "end_frame (%d) must be greater than start_frame (%d)"
            % (end_frame, start_frame))
    try:
        same_path = (os.path.abspath(source_path) ==
                     os.path.abspath(target_path))
    except TypeError:
        raise AAFExtractError(
            "invalid source or target path: %r -> %r"
            % (source_path, target_path))
    if same_path:
        raise AAFExtractError(
            "target path must differ from the source path: %s" % source_path)
    n_frames = end_frame - start_frame
    n_samples = n_frames * SAMPLES_PER_FRAME

    try:
        source = _open_source(source_path)
        try:
            comp = _find_composition_mob(source, mob_id)
            resolver = _Resolver(source)
            plans = []
            for track_number in track_numbers:
                slot = resolver.find_sound_slot(comp, track_number)
                plans.append(resolver.plan_track(
                    comp, slot, track_number, start_frame, n_frames,
                    n_samples))

            # validate every tape reference before touching the target
            tapes = _TapeCache(source)
            for plan in plans:
                for run in plan.runs:
                    tapes.get(run.mob).check_range(run.src_start, run.length)

            tmp_path = _temp_path_for(target_path)
            try:
                out = AAFFile(tmp_path, 'w')
                try:
                    out_comp = out.create.CompositionMob()
                    out_comp.name = "%s (frames %d-%d)" % (
                        comp.name or "Composition", start_frame, end_frame)
                    out.content.mobs.append(out_comp)

                    usages = []
                    for plan in plans:
                        pcm, plan_usages = _extract_pcm(plan, tapes)
                        usages.extend(plan_usages)
                        _write_track(out, out_comp, plan, pcm)
                    out.close()
                except Exception:
                    _abort(out)
                    raise
                os.replace(tmp_path, target_path)
            except Exception:
                _remove_quietly(tmp_path)
                raise

            return _build_missing_report(usages)
        finally:
            _close_quietly(source)
    except AAFExtractError:
        raise
    except Exception as exc:
        raise AAFExtractError(
            "cannot export tracks from %s: %s" % (source_path, exc)) from exc


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        description="Export selected audio tracks of an AAF composition "
                    "into a standalone AAF file and report missing "
                    "source samples.")
    parser.add_argument('source', help="source AAF file (read-only)")
    parser.add_argument('mob_id', help="composition mob id (UMID, with or "
                                       "without the urn:smpte:umid: prefix)")
    parser.add_argument('tracks', help="comma separated track numbers")
    parser.add_argument('start', type=int, help="first frame (inclusive)")
    parser.add_argument('end', type=int, help="end frame (exclusive)")
    parser.add_argument('target', help="target AAF file")
    args = parser.parse_args(argv)

    try:
        tracks = [int(t) for t in args.tracks.split(',') if t.strip()]
        report = export_audio_tracks(args.source, args.mob_id, tracks,
                                     args.start, args.end, args.target)
    except AAFExtractError as exc:
        parser.exit(1, "error: %s\n" % exc)
    except ValueError as exc:
        parser.exit(2, "error: invalid argument: %s\n" % exc)
    if not report:
        print("no missing samples")
        return 0
    print("missing samples:")
    for entry in report:
        print("  mob %s source track %d: samples [%d, %d)"
              % (entry['mob_id'], entry['slot_id'], entry['range'][0],
                 entry['range'][1]))
        for usage in entry['usages']:
            print("    track %d: source [%d, %d) -> product [%d, %d)"
                  % (usage['track'], usage['source'][0], usage['source'][1],
                     usage['product'][0], usage['product'][1]))
    return 0


if __name__ == '__main__':
    import sys
    sys.exit(main())
