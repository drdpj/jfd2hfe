#!/usr/bin/env python3
# /// script
# requires-python = ">=3.8"
# dependencies = []
# ///
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 DanielJ
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version.  This program is distributed in the hope that it will be
# useful, but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU General
# Public License for more details: <https://www.gnu.org/licenses/>.
"""
jfd2hfe - convert ADFFS JFD floppy images (as distributed by JASPP) into HFE
bitstream images for FlashFloppy / HxC Gotek floppy emulators.

A JFD is not a bitstream: it is a list of what the floppy controller returned
for each sector the game asked for, including errors.  ADFFS replays those
errors in software.  To use the disc on real hardware the errors have to be
*caused* again, so each recorded result is turned back into the physical
feature that produces it on a WD1772 (or 82C711):

  data CRC error      ID + data written, data CRC deliberately wrong
  ID CRC error        ID field with a deliberately wrong CRC
  sector not found    sector left out (track unformatted if nothing else)
  duplicate sectors   every copy written to the track
  over-full tracks    gaps squeezed (or track lengthened) so all sectors fit
  oversize sectors    ID claims a size longer than the track; data recorded by
                      the imager runs to the end of the track, so CRC fails
  HD / FM sectors     encoded at 500 kbit/s MFM or 125 kbit/s FM
  Read Track data     track rebuilt from the raw 1772 Read Track dump

Writes HFE v1 ("HXCPICFE") by default; HFE v3 ("HXCHFEV3") with --hfe-version 3
or when weak bits are requested with --weak.

No third party dependencies.  Python 3.8+.
"""

__version__ = '1.1.0'

import argparse
import gzip
import os
import struct
import sys
import zipfile
from collections import Counter

# ----------------------------------------------------------------------------
# JFD format (from ADFFS 2.88 source: file_types/JFD_struct, constants,
# adfs/discop, and the !ADFFS.imaging.imageJFD2 imager).  Little endian.
#
#   0   "JFDI"
#   4   min ADFFS version required (e.g. 217, 220, 286)
#   8   file size (uncompressed)
#   12  disc sequence (b0-7 disc no, b16-23 of total)
#   16  JASPP ID
#   20  release
#   24  track table offset
#   28  sector table offset
#   32  data table offset
#   36  delta track table offset   (0 if none)
#   40  delta sector table offset
#   44  delta data offset
#   48  title (256 bytes)
#   304 bit flags (b0 write-protect, b1 auto-flush, ...)
#   308 FPS * 2
#   312 length of !Obey file (stored at the end of the data table)
#
# Track table: one word per track (index cyl*2+head, up to 166): offset into
# the sector table, or -1 if the track was never imaged.
#
# Sector table entry: two words; a track's list is terminated by -1.
#   word 0: b0-3   log2(size)-7
#           b4     ID CRC error
#           b5     data CRC error
#           b6     sector not found
#           b7     "slow" sector (imager: track marked as protection)
#           b8-15  sector number
#           b16-19 density (1=SD/FM 2=DD 4=QD/HD 8=OD)
#           b20    DiscOp 3 (raw Read Track) data: data = <len word><bytes>
#           b23    delta write (rewritten by the user; data in delta area)
#           b24-31 time from index in ms (&FF = unknown; the imager only
#                  ever *estimates* it as sector*200/spt)
#   word 1: offset into the data table
#
# Pre-2.86 JFDs have one spare word at the end of the sector table.  ADFFS
# moves its in-memory buffer to absorb it, but sector data offsets are still
# relative to the data offset given in the header.
# ----------------------------------------------------------------------------

F_ID_CRC = 1 << 4
F_DATA_CRC = 1 << 5
F_NOT_FOUND = 1 << 6
F_SLOW = 1 << 7
F_DO3 = 1 << 20
F_DELTA = 1 << 23
F_ERRORS = F_ID_CRC | F_DATA_CRC | F_NOT_FOUND

DENSITY_RATE = {1: 125, 2: 250, 4: 500, 8: 1000}  # data rate, kbit/s
DENSITY_NAME = {1: 'SD', 2: 'DD', 4: 'HD', 8: 'ED'}
TRACK_MS = 200   # 300 RPM


class JFDError(Exception):
    pass


class Sector:
    __slots__ = ('num', 'sizecode', 'density', 'flags', 'time', 'data')

    def __init__(self, word, data=None):
        self.sizecode = word & 0xF
        self.flags = word & 0x00F000F0
        self.num = (word >> 8) & 0xFF
        self.density = (word >> 16) & 0xF
        self.time = word >> 24
        self.data = data

    @classmethod
    def blank(cls, num, sizecode, density):
        return cls(sizecode | num << 8 | density << 16, bytes(128 << sizecode))

    @property
    def size(self):
        return 128 << self.sizecode

    @property
    def rate(self):
        return DENSITY_RATE[self.density]

    def describe(self):
        s = 's%d/%d' % (self.num, self.size)
        if self.density != 2:
            s += ' ' + DENSITY_NAME.get(self.density, 'density%d' % self.density)
        for f, c in ((F_ID_CRC, 'ID-CRC'), (F_DATA_CRC, 'DATA-CRC'),
                     (F_NOT_FOUND, 'NOT-FOUND'), (F_DO3, 'READ-TRACK'),
                     (F_DELTA, 'delta')):
            if self.flags & f:
                s += ' ' + c
        return s


class JFD:
    def __init__(self, source):
        """source: a path, or the (gzipped) JFD file contents as bytes."""
        if isinstance(source, (bytes, bytearray)):
            raw = bytes(source)
        else:
            with open(source, 'rb') as f:
                raw = f.read()
        try:
            d = gzip.decompress(raw)
        except OSError:
            d = raw                     # tolerate an uncompressed JFD
        if d[:4] != b'JFDI':
            raise JFDError('not a JFD file')
        (self.min_version, self.size, self.sequence, self.id, self.release,
         tt, st, dt, dtt, dst, ddt) = struct.unpack_from('<11I', d, 4)
        self.title = d[48:304].split(b'\0')[0].decode('latin-1').strip()
        self.bit_flags, self.fps, self.obey_len = struct.unpack_from('<3I', d, 304)
        if not (tt < st < dt <= len(d)):
            raise JFDError('bad table offsets')

        # Pre-2.86 JFDs have a spare word at the end of the sector table.
        # ADFFS shuffles its in-memory buffer to absorb it, but the data
        # still starts at the header's data offset in the file.
        self.old_structure = struct.unpack_from('<I', d, dt - 4)[0] != 0xFFFFFFFF
        data = bytearray(d[dt:min(self.size, len(d))])
        self.obey = bytes(data[len(data) - self.obey_len:]) if self.obey_len else b''

        self.has_delta = bool(dtt)
        if dtt:
            # Delta (user-saved) sectors: the delta tables replace the main
            # ones; delta data follows them in table order and lands at the
            # offset each delta entry names (see file_types/JFD).
            while len(data) % 4:
                data.append(0)
            pos = ddt
            for _, p in self._entries(d, dtt, dst):
                w, off = struct.unpack_from('<2I', d, p)
                if w & F_DELTA:
                    n = 128 << (w & 0xF)
                    if len(data) < off + n:
                        data.extend(bytes(off + n - len(data)))
                    data[off:off + n] = d[pos:pos + n]
                    pos += n
            tt, st = dtt, dst
        self.data = bytes(data)

        self.tracks = {}
        for t, p in self._entries(d, tt, st):
            w, off = struct.unpack_from('<2I', d, p)
            self.tracks.setdefault(t, []).append(Sector(w, self._data(w, off)))

    @staticmethod
    def _entries(d, tt, st):
        for t in range((st - tt) // 4):
            off = struct.unpack_from('<I', d, tt + 4 * t)[0]
            if off == 0xFFFFFFFF:
                continue
            p = st + off
            while struct.unpack_from('<I', d, p)[0] != 0xFFFFFFFF:
                yield t, p
                p += 8

    def _data(self, w, off):
        if w & F_DO3:
            n = struct.unpack_from('<I', self.data, off)[0]
            return self.data[off + 4:off + 4 + n]
        if w & (F_ID_CRC | F_NOT_FOUND):
            return None                 # imager stores no data for these
        n = 128 << (w & 0xF)
        data = self.data[off:off + n]
        if len(data) != n:
            raise JFDError('sector data out of range')
        return data


# ----------------------------------------------------------------------------
# CRC-CCITT as used by the WD1772 / 82C711 (poly 0x1021, init 0xFFFF)
# ----------------------------------------------------------------------------

_CRC_TAB = []
for _i in range(256):
    _c = _i << 8
    for _ in range(8):
        _c = ((_c << 1) ^ 0x1021) if _c & 0x8000 else (_c << 1)
    _CRC_TAB.append(_c & 0xFFFF)


def crc16(data, crc=0xFFFF):
    for b in data:
        crc = ((crc << 8) & 0xFFFF) ^ _CRC_TAB[(crc >> 8) ^ b]
    return crc


# ----------------------------------------------------------------------------
# Bitcell track builder.
#
# Cells are produced at the image's base cell rate (2 * HFE bitrate).  An
# encoding running slower (FM, or DD on an HD-rate image) stretches each of
# its cells over `mult` base cells: the cell value followed by zeros, which
# produces exactly the same flux timing.
# ----------------------------------------------------------------------------

MFM_SYNC_A1 = 0x4489     # A1 with a missing clock
MFM_SYNC_C2 = 0x5224     # C2 with a missing clock (index mark)
FM_CLOCK_MARK = 0xC7     # FM clock pattern for ID / data marks
FM_CLOCK_IAM = 0xD7      # FM clock pattern for the index mark


def _mfm_table():
    """MFM cells for each byte, indexed [prev_data_bit][byte]."""
    t = [[0] * 256, [0] * 256]
    for p0 in (0, 1):
        for b in range(256):
            w, p = 0, p0
            for i in range(7, -1, -1):
                d = (b >> i) & 1
                w = (w << 2) | ((0 if (p or d) else 1) << 1) | d
                p = d
            t[p0][b] = w
    return t


MFM = _mfm_table()


def _fm_word(clock, data):
    w = 0
    for i in range(7, -1, -1):
        w = (w << 2) | (((clock >> i) & 1) << 1) | ((data >> i) & 1)
    return w


class TrackBuilder:
    def __init__(self, base_rate):
        self.base_rate = base_rate
        self.cells = bytearray()
        self.weak = []                  # (start_cell, ncells)
        self.prev = 0                   # last MFM data bit written
        self._cache = {}

    def mult(self, rate):
        m, r = divmod(self.base_rate, rate)
        if r or not m:
            raise JFDError('%d kbit/s cannot be represented at %d kbit/s'
                           % (rate, self.base_rate))
        return m

    def cells_per_byte(self, rate):
        return 16 * self.mult(rate)

    def _word(self, w, m):
        key = (w, m)
        c = self._cache.get(key)
        if c is None:
            c = bytearray()
            for i in range(15, -1, -1):
                c.append((w >> i) & 1)
                c += bytes(m - 1)
            self._cache[key] = c = bytes(c)
        self.cells += c

    def mfm(self, data, rate):
        m = self.mult(rate)
        p = self.prev
        for b in data:
            self._word(MFM[p][b], m)
            p = b & 1
        self.prev = p

    def mfm_sync(self, word, byte, rate):
        self._word(word, self.mult(rate))
        self.prev = byte & 1

    def fm(self, data, rate, clock=0xFF):
        m = self.mult(rate)
        for b in data:
            self._word(_fm_word(clock, b), m)

    def __len__(self):
        return len(self.cells)


# ----------------------------------------------------------------------------
# Track layout
# ----------------------------------------------------------------------------

class Gaps:
    def __init__(self, fm):
        self.fm = fm
        self.filler = 0xFF if fm else 0x4E
        self.sync = 6 if fm else 12          # 00 bytes before a mark
        self.marklen = 1 if fm else 4        # (A1 A1 A1) FE/FB
        self.gap2 = 11 if fm else 22
        self.gap2_min = 6 if fm else 12      # DAM still well inside the
                                             # controllers' search window
        self.gap3_std = 27 if fm else 90     # PRM2-270: 90 for ADFS MFM
        self.gap3_min = 4 if fm else 8
        self.gap4a_std = 40 if fm else 80
        self.gap1_std = 26 if fm else 50

    def gap2_cut(self, cut):
        """gap2 shortened by `cut` MFM bytes (half as many for FM)."""
        return max(self.gap2_min, self.gap2 - (cut // 2 if self.fm else cut))

    def sector_len(self, sec, data_len=None, cut=0):
        n = sec.size if data_len is None else data_len
        return (self.sync + self.marklen + 6 + self.gap2_cut(cut) +
                self.sync + self.marklen + n + 2)


TAIL_MARGIN_PCT = 2.0   # default spare revolution after the last sector (%)


def nominal_cells(base_rate):
    return base_rate * 2 * TRACK_MS


def write_mark(tb, fm, mark, rate):
    if fm:
        tb.fm(bytes(6), rate)
        tb.fm(bytes([mark]), rate, FM_CLOCK_IAM if mark == 0xFC else FM_CLOCK_MARK)
    else:
        tb.mfm(bytes(12), rate)
        sync, byte = (MFM_SYNC_C2, 0xC2) if mark == 0xFC else (MFM_SYNC_A1, 0xA1)
        for _ in range(3):
            tb.mfm_sync(sync, byte, rate)
        tb.mfm(bytes([mark]), rate)


def mark_prefix(fm, mark):
    return bytes([mark]) if fm else b'\xA1\xA1\xA1' + bytes([mark])


def write_sector(tb, cyl, head, sec, gap3, opts, notes, room=None, cut=0):
    """Write ID + data field.  `room`, if given, is the number of data bytes
    that fit before the end of the track (for oversize sectors).  `cut`
    shortens gap2 on over-full tracks (see Gaps.gap2_cut)."""
    fm = sec.density == 1
    rate = sec.rate
    g = Gaps(fm)
    enc = (lambda b: tb.fm(b, rate)) if fm else (lambda b: tb.mfm(b, rate))

    idf = bytes([cyl, head, sec.num, sec.sizecode])
    write_mark(tb, fm, 0xFE, rate)
    crc = crc16(mark_prefix(fm, 0xFE) + idf)
    if sec.flags & F_ID_CRC:
        crc ^= 0xFFFF
    enc(idf + struct.pack('>H', crc))
    enc(bytes([g.filler]) * g.gap2_cut(cut))

    data = sec.data if sec.data is not None else bytes(sec.size)
    write_mark(tb, fm, 0xFB, rate)
    if room is not None and room < len(data) + 2:
        # Oversize sector: the recorded read ran on past the end of the
        # track.  Write what fits; the CRC can never be reached.
        enc(data[:room])
        notes.append('s%d: %d-byte sector, %d bytes fit on the track '
                     '(oversize read -> CRC error)' % (sec.num, sec.size, room))
        return
    crc = crc16(mark_prefix(fm, 0xFB) + data)
    if sec.flags & F_DATA_CRC:
        crc ^= 0xFFFF
        if opts.weak:
            n = min(opts.weak, len(data))
            cpb = tb.cells_per_byte(rate)
            tb.weak.append((len(tb) + (len(data) - n) * cpb, n * cpb))
            notes.append('s%d: last %d bytes weak' % (sec.num, n))
    enc(data + struct.pack('>H', crc))
    enc(bytes([g.filler]) * gap3)


def build_sector_track(cyl, head, secs, base_rate, opts, notes):
    tb = TrackBuilder(base_rate)
    nominal = nominal_cells(base_rate)
    if not secs:
        tb.mfm(b'\x4E' * (nominal // tb.cells_per_byte(250)), 250)
        return tb

    # Layout is computed in base cells, so a track mixing FM, DD and HD
    # sectors is budgeted correctly: each sector (and its gaps) is written
    # at its own rate.
    first = secs[0]
    fm = first.density == 1
    rate = first.rate
    g = Gaps(fm)
    cpb = tb.cells_per_byte
    enc = (lambda b: tb.fm(b, rate)) if fm else (lambda b: tb.mfm(b, rate))

    def cells(sec, nbytes=None, cut=0):
        return Gaps(sec.density == 1).sector_len(sec, nbytes, cut) * cpb(sec.rate)

    # Oversize sector (longer than a whole revolution): it must be the last
    # thing on the track, with its data running up to the index.
    oversize = [s for s in secs if cells(s) > nominal]
    normal = [s for s in secs if s not in oversize]
    gap_unit = sum(cpb(s.rate) for s in secs)          # cells per gap3 byte
    std_pre = (g.gap4a_std + g.sync + g.marklen + g.gap1_std) * cpb(rate)
    short_pre = 16 * cpb(rate)
    cut = 0
    if oversize:
        if len(oversize) > 1 or secs[-1] is not oversize[0]:
            notes.append('WARNING: oversize sector not last on track')
        iam, gap3 = True, g.gap3_std
    else:
        # Leave TAIL_MARGIN of the revolution empty after the last sector.
        # A real floppy written by Greaseweazle is cut off at the index, so
        # a drive spinning a little fast would otherwise lose the end of the
        # last sector.  Fit in order of preference: standard layout; no
        # index mark; shorter gap2 (the game only reads these tracks, and
        # the data mark stays well inside the controller's search window);
        # finally, the tightest layout, with whatever margin that leaves.
        pct = getattr(opts, 'tail_margin', TAIL_MARGIN_PCT)
        margin = int(nominal * pct / 100)
        g2span = (g.gap2 - g.gap2_min) * (2 if fm else 1)
        attempts = [(True, 0, margin), (False, 0, margin)]
        attempts += [(False, c, margin) for c in range(1, g2span + 1)]
        for iam, cut, want in attempts:
            body = sum(cells(s, cut=cut) for s in normal)
            pre = std_pre if iam else short_pre
            gap3 = (nominal - pre - body - want) // gap_unit
            if gap3 >= g.gap3_min:
                break
        else:
            # The margin can't be met: use the tightest layout, which leaves
            # as much spare as possible.
            iam, cut, gap3 = False, g2span, g.gap3_min
        gap3 = min(gap3, g.gap3_std)
        if not iam:
            what = '%d sectors squeezed onto track (gap3=%d' % (len(secs), gap3)
            if cut:
                what += ', gap2 shortened by %d' % cut
            notes.append(what + ')')

    enc(bytes([g.filler]) * (g.gap4a_std if iam else 16))
    if iam:
        write_mark(tb, fm, 0xFC, rate)
        enc(bytes([g.filler]) * g.gap1_std)
    for s in secs:
        room = None
        if s in oversize:
            room = (nominal - len(tb)) // cpb(s.rate) - (Gaps(s.density == 1).sector_len(s, 0) - 2)
        write_sector(tb, cyl, head, s, gap3, opts, notes, room, cut)
    if not oversize:
        spare = nominal - len(tb) + gap3 * cpb(secs[-1].rate)
        if 0 <= spare < margin:
            notes.append('only %.1f%% of the revolution spare after the last '
                         'sector (asked for %g%%)' % (spare * 100.0 / nominal, pct))

    rates = sorted({DENSITY_NAME[s.density] for s in secs})
    if len(rates) > 1:
        notes.append('mixed-rate track (%s)' % '+'.join(rates))
    if len(tb) > nominal:
        notes.append('track %.1f%% longer than 200ms; it will rotate slightly slower'
                     % ((len(tb) - nominal) * 100.0 / nominal))
    else:
        last = secs[-1]
        lfm = last.density == 1
        while len(tb) + cpb(last.rate) <= nominal:
            (tb.fm if lfm else tb.mfm)(bytes([Gaps(lfm).filler]), last.rate)
        tb.cells += bytes(nominal - len(tb))
    return tb


def build_read_track(raw, density, base_rate):
    """Rebuild an MFM track from a WD1772 Read Track dump.

    Read Track returns every byte between index pulses, but cannot show which
    bytes had missing clocks.  Restore them by rule: up to three A1s right
    before FE/FB/F8-FA, or C2s right before FC, are sync marks."""
    if density == 1:
        return None
    rate = DENSITY_RATE[density]
    tb = TrackBuilder(base_rate)
    sync = bytearray(len(raw))
    for i in range(1, len(raw)):
        b = raw[i]
        s = 0xA1 if b in (0xFE, 0xFB, 0xF8, 0xF9, 0xFA) else 0xC2 if b == 0xFC else None
        if s is None:
            continue
        j = i - 1
        while j >= 0 and i - j <= 3 and raw[j] == s:
            sync[j] = 1
            j -= 1
    for i, b in enumerate(raw):
        if sync[i]:
            tb.mfm_sync(MFM_SYNC_A1 if b == 0xA1 else MFM_SYNC_C2, b, rate)
        else:
            tb.mfm(bytes([b]), rate)
    nominal = nominal_cells(base_rate)
    while len(tb) < nominal:
        tb.mfm(b'\x4E', rate)
    return tb


# ----------------------------------------------------------------------------
# Verification: read the generated bitstream back like a floppy controller and
# check every sector in the JFD gives the recorded result.
# ----------------------------------------------------------------------------

def _decode_byte(s, p):
    v = 0
    for i in range(8):
        v = (v << 1) | (s[p + 2 * i + 1] == 49)   # '1'
    return v


def scan_fields(cells, base_rate, rate, fm):
    """Find all ID / data fields at a given data rate.
    Returns list of dicts with kind, pos (in base cells), and decoder."""
    m = base_rate // rate
    c = bytes(cells[::m])
    c = c + c[:len(c) // 2]                         # allow wrap past index
    s = c.translate(bytes.maketrans(b'\x00\x01', b'01'))
    if fm:
        pats = {format(_fm_word(FM_CLOCK_MARK, mk), '016b').encode(): mk
                for mk in (0xFE, 0xFB, 0xF8)}
    else:
        pats = {format(MFM_SYNC_A1, '016b').encode() * 3: None}
    out = []
    limit = len(cells) // m
    for pat, mk in pats.items():
        pos = s.find(pat)
        while pos != -1 and pos < limit:
            p = pos + len(pat)
            if mk is None:
                mark = _decode_byte(s, p)
                p += 16
            else:
                mark = mk
            pre = mark_prefix(fm, mark)
            if mark in (0xFE, 0xFB, 0xF8):
                out.append((pos * m, mark, s, p, pre))
            pos = s.find(pat, pos + 1)
    out.sort(key=lambda f: f[0])
    return out


def read_field(f, n):
    _, _, s, p, pre = f
    n = min(n, (len(s) - p) // 16)
    return bytes(_decode_byte(s, p + 16 * i) for i in range(n)), pre


def verify_track(tb, cyl, head, secs, base_rate):
    problems = []
    by_rate = {}
    for s in secs:
        key = (s.rate, s.density == 1)
        if key not in by_rate:
            by_rate[key] = scan_fields(tb.cells, base_rate, *key)
    nominal_bytes = {}
    for s in secs:
        fields = by_rate[(s.rate, s.density == 1)]
        ids = []
        for i, f in enumerate(fields):
            if f[1] != 0xFE:
                continue
            b, pre = read_field(f, 6)
            if len(b) == 6 and b[0] == cyl and b[2] == s.num:
                ids.append((i, b, crc16(pre + b) == 0))
        good = [x for x in ids if x[2]]
        if s.flags & F_NOT_FOUND:
            if good:
                problems.append('s%d should not be found' % s.num)
            continue
        if s.flags & F_ID_CRC:
            if good or not ids:
                problems.append('s%d should have a bad ID CRC' % s.num)
            continue
        if not good:
            problems.append('s%d not found' % s.num)
            continue
        if s.flags & F_DO3 or s.data is None:
            continue
        ok = False
        for i, b, _ in good:
            nxt = fields[i + 1] if i + 1 < len(fields) else None
            if nxt is None or nxt[1] not in (0xFB, 0xF8):
                continue
            body, pre = read_field(nxt, s.size + 2)
            on_track = (len(tb.cells) - nxt[0]) // tb.cells_per_byte(s.rate) - 8
            if on_track < s.size + 2:
                # Oversize: the read runs past the index, so it can only
                # match the recording up to there, and must fail CRC.
                ok |= (bool(s.flags & F_DATA_CRC) and crc16(pre + body) != 0
                       and body[:on_track] == s.data[:on_track])
                continue
            crc_ok = crc16(pre + body) == 0
            ok |= body[:s.size] == s.data and crc_ok == (not s.flags & F_DATA_CRC)
        if not ok:
            problems.append('s%d data/CRC mismatch' % s.num)
    return problems


# ----------------------------------------------------------------------------
# Disc conversion
# ----------------------------------------------------------------------------

def disc_geometry(jfd):
    """(sizecode, density, ids) of the disc's normal tracks; ids is the
    range of sector numbers on one (usually 0..spt-1, but some formats count
    from 1)."""
    shapes = Counter()
    for secs in jfd.tracks.values():
        for s in secs:
            if not s.flags & (F_ERRORS | F_DO3 | F_SLOW):
                shapes[(s.sizecode, s.density)] += 1
    if not shapes:
        return 3, 2, range(5)
    sizecode, density = shapes.most_common(1)[0][0]
    # Sector numbering: the commonest per-track range, not the highest
    # sector number on the disc.  Protection tracks are often unflagged but
    # numbered oddly (Topologika: random IDs up to 219; ArcPinball: 5-9).
    counts = Counter()
    for secs in jfd.tracks.values():
        nums = [s.num for s in secs
                if (s.sizecode, s.density) == (sizecode, density)
                and not s.flags & (F_ERRORS | F_DO3 | F_SLOW)]
        if nums:
            counts[(min(min(nums), 1), max(nums))] += 1
    lo, hi = max(counts.items(), key=lambda kv: (kv[1], kv[0][1]))[0]
    return sizecode, density, range(lo, hi + 1)


def is_special(secs, geom):
    """Anything the imager marked, or not shaped like a normal track."""
    nums = [s.num for s in secs]
    return (any(s.flags & (F_ERRORS | F_DO3 | F_SLOW) for s in secs)
            or len(nums) != len(set(nums))
            or any((s.sizecode, s.density) != geom[:2] for s in secs)
            or not set(nums) <= set(geom[2]))


def plan_track(jfd, t, geom, opts):
    """Return (sectors to write in physical order, Read Track sector, notes)."""
    sizecode, density, ids = geom
    secs = jfd.tracks.get(t)
    if secs is None:
        if opts.strict:
            return [], None, []
        return [Sector.blank(n, sizecode, density) for n in ids], None, []

    if is_special(secs, geom):
        odd = [s for s in secs if s.flags & F_ERRORS or s.flags & F_DO3
               or (s.sizecode, s.density) != geom[:2]]
        if len(odd) > 4:
            # Summarise long runs of plain odd-shaped sectors.
            plain = [s for s in odd if not s.flags & (F_ERRORS | F_DO3)]
            shapes = Counter('%d-byte %s' % (s.size, DENSITY_NAME[s.density])
                             for s in plain)
            notes = ['%d x %s sectors (%s)' % (k, sh, ','.join(
                        str(s.num) for s in plain)) for sh, k in shapes.items()]
            notes += [s.describe() for s in odd if s not in plain]
        else:
            notes = [s.describe() for s in odd]
        nums = Counter(s.num for s in secs if not s.flags & F_DO3)
        notes += ['s%d x%d (duplicate)' % (n, k) for n, k in nums.items() if k > 1]
        if any(s.flags & F_SLOW for s in secs) and not notes:
            notes.append('marked as protection')
        do3 = next((s for s in secs if s.flags & F_DO3), None)
        if not opts.no_sort and all(s.time != 0xFF for s in secs):
            secs = sorted(secs, key=lambda s: s.time)
        # Keep the imager's order otherwise: for tracks read via Read Track
        # it is the physical order from the index.
        out = [s for s in secs if not s.flags & (F_NOT_FOUND | F_DO3)]

        # A normally-shaped track whose only oddity is data CRC errors (or a
        # protection mark) was fully formatted on the original disc: fill in
        # the sectors nobody read.  Anything with missing / bad-ID sectors,
        # duplicates or odd shapes is left exactly as recorded.
        nums = [s.num for s in out]
        if (not opts.strict and not do3
                and not any(s.flags & (F_NOT_FOUND | F_ID_CRC) for s in secs)
                and len(nums) == len(set(nums)) and nums == sorted(nums)
                and all((s.sizecode, s.density) == geom[:2] for s in out)
                and set(nums) <= set(ids)):
            have = {s.num: s for s in out}
            out = [have.get(n) or Sector.blank(n, sizecode, density)
                   for n in ids]
            if len(out) > len(have):
                notes.append('%d unread sector(s) filled blank'
                             % (len(out) - len(have)))
        return out, do3, notes

    # Normal track.  Sectors the game never read are written blank, so the
    # disc is completely formatted (ADFFS >= 2.86 does the same: unread
    # sectors read as blank).
    if opts.strict:
        return sorted(secs, key=lambda s: s.num), None, []
    have = {s.num: s for s in secs}
    return [have.get(n) or Sector.blank(n, sizecode, density)
            for n in ids], None, []


def zone_check(m):
    """ADFS new-map zone check byte (RISC OS map_zone_valid_byte)."""
    s0 = s1 = s2 = s3 = 0
    rover = len(m) - 4
    while rover > 0:
        s0 += m[rover] + (s3 >> 8)
        s3 &= 0xFF
        s1 += m[rover + 1] + (s0 >> 8)
        s0 &= 0xFF
        s2 += m[rover + 2] + (s1 >> 8)
        s1 &= 0xFF
        s3 += m[rover + 3] + (s2 >> 8)
        s2 &= 0xFF
        rover -= 4
    s0 += s3 >> 8
    s1 += m[1] + (s0 >> 8)
    s2 += m[2] + (s1 >> 8)
    s3 += m[3] + (s2 >> 8)
    return (s0 ^ s1 ^ s2 ^ s3) & 0xFF


def adfs_sanity(jfd):
    """Check the data looks like an ADFS disc where we expect one.
    Returns (ok, description)."""
    t0 = {s.num: s for s in jfd.tracks.get(0, []) if s.data and s.size == 1024
          and not s.flags & F_ERRORS}
    s0, s1 = t0.get(0), t0.get(1)
    if s0 is None:
        return True, 'no track 0 sector 0 to check'
    if zone_check(s0.data) == s0.data[0] and s0.data[4] in (8, 9, 10, 11):
        return True, 'ADFS new map (E/F) checks OK'
    if s1 is not None and s1.data[1:5] in (b'Hugo', b'Nick'):
        return True, 'ADFS old map (D) root directory found'
    for shift in (4, -4):
        # Is the map merely misaligned?  (Classic data offset mistake.)
        a = s0.data[shift:] if shift > 0 else bytes(-shift) + s0.data[:shift]
        if zone_check(a) == a[0] and a[4] == 10:
            return False, ('track 0 looks shifted by %d bytes: JFD data '
                           'offset problem' % shift)
    return True, 'track 0 is not a recognisable ADFS map (non-ADFS boot disc?)'


def convert(source, out_path, opts, log, label=None):
    """Convert one JFD (path or bytes) to out_path.  Returns the number of
    verification problems."""
    path = label or source
    jfd = JFD(source)
    geom = disc_geometry(jfd)
    ok, why = adfs_sanity(jfd)
    if not ok:
        raise JFDError(why)

    densities = {s.density for secs in jfd.tracks.values() for s in secs}
    densities.add(geom[1])
    if 8 in densities:
        raise JFDError('ED (1 Mbit/s) sectors cannot be represented in HFE')
    base_rate = 500 if 4 in densities else 250

    last_cyl = max(jfd.tracks) // 2 if jfd.tracks else 79
    ncyl = opts.cylinders or (last_cyl + 1 if opts.strict else max(80, last_cyl + 1))

    seq = jfd.sequence
    log('%s' % os.path.basename(path))
    log('  JFD v%d.%02d, F%07d disc %d of %d%s; %s, %d x %d byte sectors, %s'
        % (jfd.min_version // 100, jfd.min_version % 100, jfd.id,
           seq & 0xFF, (seq >> 16) & 0xFF,
           (', "%s"' % jfd.title) if jfd.title else '',
           DENSITY_NAME[geom[1]], len(geom[2]), 128 << geom[0],
           'write-protected' if jfd.bit_flags & 1 else 'writable'))
    log('  %s' % why)
    if jfd.has_delta:
        log('  user-saved (delta) sectors merged')
    if jfd.obey:
        log('  note: JFD carries an ADFFS !Obey boot script; it is not part of '
            'the disc and is not converted')

    tracks = {}
    problems = 0
    for cyl in range(ncyl):
        for head in range(2):
            t = cyl * 2 + head
            secs, do3, notes = plan_track(jfd, t, geom, opts)
            tb = None
            if do3 is not None and do3.data:
                tb = build_read_track(do3.data, do3.density, base_rate)
                if tb is not None:
                    p = verify_track(tb, cyl, head, secs, base_rate)
                    if p:
                        notes.append('Read-Track rebuild disagrees with sector '
                                     'records (%s); using sector layout' % '; '.join(p))
                        tb = None
                    else:
                        notes.append('rebuilt from Read-Track data')
            if tb is None:
                tb = build_sector_track(cyl, head, secs, base_rate, opts, notes)
            p = verify_track(tb, cyl, head, jfd.tracks.get(t, []), base_rate)
            if p:
                problems += len(p)
                notes.append('VERIFY FAILED: ' + '; '.join(p))
            tracks[t] = tb
            if notes:
                log('  c%02d h%d: %s' % (cyl, head, ', '.join(notes)))

    v3 = opts.hfe_version == 3 or any(tb.weak for tb in tracks.values())
    img = write_hfe(tracks, ncyl, base_rate, v3,
                    write_allowed=opts.writable or not jfd.bit_flags & 1,
                    fm_only=densities == {1})
    with open(out_path, 'wb') as f:
        f.write(img)
    log('  -> %s: HFE v%d, %d cylinders, %d kbit/s%s'
        % (out_path, 3 if v3 else 1, ncyl, base_rate,
           ', %d VERIFY PROBLEMS' % problems if problems else ', verified'))
    return problems


# ----------------------------------------------------------------------------
# HFE writer
# ----------------------------------------------------------------------------

def _rev8(b):
    return int('{:08b}'.format(b)[::-1], 2)


# HFE v3 opcodes as stored in the file (bit-reversed, low nibble 0xF).
V3_NOP, V3_INDEX, V3_BITRATE, V3_SKIP, V3_RAND = 0x0F, 0x8F, 0x4F, 0xCF, 0x2F


def pack_v1(cells):
    # HFE sends bit 0 of each byte first: reversing the whole cell string
    # and reading it as a little-endian integer does exactly that.
    s = bytes(cells).translate(bytes.maketrans(b'\x00\x01', b'01'))[::-1]
    return bytearray(int(s or b'0', 2).to_bytes((len(cells) + 7) // 8, 'little'))


def pack_v3(tb):
    cells = tb.cells
    weak = bytearray(len(cells))
    for s, n in tb.weak:
        weak[s:s + n] = b'\x01' * len(weak[s:s + n])
    # Every v3 track starts by setting its bitrate: cell time in 1/36 us.
    out = bytearray([V3_BITRATE, _rev8(18000 // tb.base_rate)])
    i, n = 0, len(cells)
    while i < n:
        k = min(8, n - i)
        if k == 8 and weak[i] and all(weak[i:i + 8]):
            out.append(V3_RAND)
            i += 8
            continue
        if k == 8:
            b = 0
            for j in range(8):
                b |= cells[i + j] << j
            if (b & 0xF) != 0xF:
                out.append(b)
                i += 8
                continue
            k = 7                       # would look like an opcode
        # Emit k (<8) cells: SKIP n tells the reader to ignore the first
        # n bits of the following byte.
        skip = 8 - k
        b = 0
        for j in range(k):
            b |= cells[i + j] << (j + skip)
        out += bytes([V3_SKIP, _rev8(skip), b])
        i += k
    return out


def write_hfe(tracks, ncyl, base_rate, v3, write_allowed, fm_only):
    lut_blocks = (ncyl * 4 + 511) // 512
    tlut = bytearray()
    tdat = bytearray()
    for cyl in range(ncyl):
        sides = []
        for head in range(2):
            tb = tracks[cyl * 2 + head]
            sides.append(pack_v3(tb) if v3 else pack_v1(tb.cells))
        # Both sides share one length: extend the shorter with gap filler.
        n = max(len(s) for s in sides)
        for s in sides:
            if len(s) < n:
                if v3:
                    s += bytes([V3_NOP]) * (n - len(s))
                else:
                    pad = TrackBuilder(base_rate)
                    pad.mfm(b'\x4E' * ((n - len(s)) * 8 // pad.cells_per_byte(250) + 1), 250)
                    s += pack_v1(pad.cells[:(n - len(s)) * 8])
        if 2 * n > 0xFFFF:
            raise JFDError('cylinder %d too long for HFE' % cyl)
        tlut += struct.pack('<HH', 1 + lut_blocks + len(tdat) // 512, 2 * n)
        fill = V3_NOP if v3 else 0x88
        for b in range(0, n, 256):
            for s in sides:
                chunk = s[b:b + 256]
                tdat += chunk + bytes([fill]) * (256 - len(chunk))

    hdr = struct.pack('<8s4B2H2BH2B',
                      b'HXCHFEV3' if v3 else b'HXCPICFE',
                      0, ncyl, 2,
                      2 if fm_only else 0,     # ISOIBM_FM / ISOIBM_MFM
                      base_rate,
                      300,                     # rpm
                      0x07,                    # generic Shugart DD
                      1,
                      1,                       # track LUT at block 1
                      0xFF if write_allowed else 0x00,
                      0xFF)                    # single step
    hdr += b'\xFF' * (512 - len(hdr))
    tlut += b'\xFF' * (lut_blocks * 512 - len(tlut))
    return bytes(hdr + tlut + tdat)


# ----------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(
        prog='jfd2hfe',
        description='Convert ADFFS JFD floppy images to HFE for Gotek/FlashFloppy, '
                    'recreating the recorded copy-protection errors.')
    ap.add_argument('--version', action='version',
                    version='%(prog)s ' + __version__)
    ap.add_argument('inputs', nargs='+',
                    help='.jfd files, JASPP .zip archives, or directories '
                         '(searched recursively for both)')
    ap.add_argument('-o', '--output',
                    help='output directory (created if needed), or an .hfe '
                         'file name when converting a single disc; default: '
                         'next to each input')
    ap.add_argument('--skip-existing', action='store_true',
                    help='skip discs whose .hfe already exists (for re-runs)')
    ap.add_argument('--hfe-version', type=int, choices=(1, 3), default=1,
                    help='HFE version (default 1; --weak forces 3)')
    ap.add_argument('--weak', type=int, default=0, metavar='N',
                    help='make the last N bytes of each data-CRC-error sector '
                         'weak (different every read). Off by default: ADFFS '
                         'returns the same bytes every time')
    ap.add_argument('--tail-margin', type=float, default=TAIL_MARGIN_PCT,
                    metavar='PCT',
                    help='%% of the revolution to keep spare after the last '
                         'sector on over-full tracks, so they survive being '
                         'written to a real floppy by a fast-spinning drive '
                         '(default %(default)g; 0 = pack as tightly as the '
                         'original)')
    ap.add_argument('--strict', action='store_true',
                    help='write only what the JFD contains: do not format '
                         'unread sectors and tracks')
    ap.add_argument('--no-sort', action='store_true',
                    help='never reorder protected sectors by recorded time')
    ap.add_argument('--cylinders', type=int, help='force the number of cylinders')
    ap.add_argument('--writable', action='store_true',
                    help='allow writes even if the JFD is flagged write-protected')
    opts = ap.parse_args(argv)
    if not 0 <= opts.tail_margin <= 10:
        ap.error('--tail-margin must be between 0 and 10')
    if opts.weak:
        opts.hfe_version = 3

    jobs = []
    for p in opts.inputs:
        jobs += find_jfds(p)
    if not jobs:
        print('no .jfd files found', file=sys.stderr)
        return 1

    many = len(jobs) > 1
    outdir = None
    if opts.output and (many or not opts.output.lower().endswith('.hfe')):
        outdir = opts.output
        os.makedirs(outdir, exist_ok=True)

    done, problems, failed, skipped = 0, [], [], 0
    written = set()
    for label, load, default_dir, stem in jobs:
        name = stem + '.hfe'
        if outdir:
            out = os.path.join(outdir, name)
        else:
            out = opts.output or os.path.join(default_dir, name)
        if out in written:
            print('%s: warning: %s already written in this run; overwriting'
                  % (label, out), file=sys.stderr)
        if opts.skip_existing and os.path.exists(out) and out not in written:
            skipped += 1
            continue
        try:
            n = convert(load(), out, opts, print, label)
            written.add(out)
            done += 1
            if n:
                problems.append(label)
        except (JFDError, struct.error, OSError, zipfile.BadZipFile) as e:
            print('%s: error: %s' % (label, e), file=sys.stderr)
            failed.append(label)

    if many:
        print()
        print('%d converted%s, %d with verify problems, %d failed'
              % (done, ' (%d skipped, already present)' % skipped if skipped else '',
                 len(problems), len(failed)))
        for label in problems:
            print('  VERIFY PROBLEMS: %s' % label)
        for label in failed:
            print('  FAILED: %s' % label)
    return 1 if problems or failed else 0


def find_jfds(path):
    """Expand a .jfd, a .zip (JASPP archive) or a directory (searched
    recursively for both) into (label, loader, default_output_dir, stem) jobs.
    JFDs inside zips are read straight from the archive, never extracted."""
    if os.path.isdir(path):
        jobs = []
        for root, dirs, files in os.walk(path):
            dirs.sort()
            for f in sorted(files):
                if f.lower().endswith(('.jfd', '.zip')):
                    jobs += find_jfds(os.path.join(root, f))
        return jobs
    if path.lower().endswith('.zip'):
        try:
            with zipfile.ZipFile(path) as z:
                members = [m for m in z.namelist()
                           if m.lower().endswith('.jfd') and not m.endswith('/')]
        except (zipfile.BadZipFile, OSError) as e:
            print('%s: error: %s' % (path, e), file=sys.stderr)
            return []

        def loader(m):
            def load():
                with zipfile.ZipFile(path) as z:
                    return z.read(m)
            return load
        return [('%s:%s' % (path, os.path.basename(m)), loader(m),
                 os.path.dirname(path), os.path.splitext(os.path.basename(m))[0])
                for m in sorted(members)]
    return [(path, (lambda p=path: p), os.path.dirname(path),
             os.path.splitext(os.path.basename(path))[0])]


if __name__ == '__main__':
    sys.exit(main())
