#!/usr/bin/env python3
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
"""Build synthetic JFD files exercising the unusual cases jfd2hfe handles.

    make_test_jfd.py OUTDIR

Writes:
  mixed.jfd   ADFS E disc whose cylinder 40 side 0 mixes FM, DD and HD
              sectors (one with a data CRC error), cylinder 41 side 0 holds
              duplicate sector IDs with different data, and cylinder 42
              side 1 is described by a raw 1772 Read Track dump.
  delta.jfd   same as a plain disc, plus a delta (user-saved) sector.
  old.jfd     pre-2.86 structure with an ADFS E map in track 0 sector 0.
"""
import gzip
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import jfd2hfe as J   # noqa: E402

F_DATA_CRC, F_SLOW, F_DO3, F_DELTA = J.F_DATA_CRC, J.F_SLOW, J.F_DO3, J.F_DELTA


def word(num, sizecode, density, flags=0, time=0xFF):
    return sizecode | flags | num << 8 | density << 16 | time << 24


def pattern(t, n, size, salt=0):
    return bytes(((t * 7 + n * 13 + i + salt) & 0xFF) for i in range(size))


def read_track_dump(cyl, head):
    """What a WD1772 Read Track returns for a standard 5x1024 track."""
    out = bytearray(b'\x4E' * 80 + bytes(12) + b'\xC2\xC2\xC2\xFC' + b'\x4E' * 50)
    for n in range(5):
        idf = bytes([cyl, head, n, 3])
        out += bytes(12) + b'\xA1\xA1\xA1\xFE' + idf
        out += struct.pack('>H', J.crc16(b'\xA1\xA1\xA1\xFE' + idf))
        out += b'\x4E' * 22 + bytes(12) + b'\xA1\xA1\xA1\xFB'
        data = pattern(cyl * 2 + head, n, 1024, 99)
        out += data + struct.pack('>H', J.crc16(b'\xA1\xA1\xA1\xFB' + data))
        out += b'\x4E' * 90
    out += b'\x4E' * (6250 - len(out))
    return bytes(out)


def build(tracks, delta=None, old=False):
    """tracks: {t: [(word, data_or_None)]}.  Returns gzipped JFD bytes.
    old=True writes a pre-2.86 structure (spare word after the sector table)."""
    hdr_len = 316
    ntr = 166
    data = bytearray()
    sect = bytearray()
    ttab = []
    for t in range(ntr):
        if t not in tracks:
            ttab.append(0xFFFFFFFF)
            continue
        ttab.append(len(sect))
        for w, d in tracks[t]:
            off = 0xFFFFFFFF
            if d is not None:
                off = len(data)
                data += d
            sect += struct.pack('<2I', w, off)
        sect += struct.pack('<2I', 0xFFFFFFFF, 0xFFFFFFFF)
    if old:
        sect += b'\0\0\0\0'
    tt = hdr_len
    st = tt + 4 * ntr
    dt = st + len(sect)
    body = struct.pack('<%dI' % ntr, *ttab) + sect + data
    size = hdr_len + len(body)
    dtt = dst = ddt = 0
    extra = b''
    if delta:
        # Delta tables: full copies of the tables with the delta flag set on
        # rewritten sectors, whose data offsets point past the original data.
        dsect = bytearray(sect)
        dpos = (len(data) + 3) & ~3
        ddata = bytearray()
        for (t, idx), newdata in delta.items():
            p = ttab[t] + 8 * idx
            w, _ = struct.unpack_from('<2I', dsect, p)
            struct.pack_into('<2I', dsect, p, w | F_DELTA, dpos)
            dpos += len(newdata)
            ddata += newdata
        while size % 4:
            body += b'\0'
            size += 1
        dtt = size
        dst = dtt + 4 * ntr
        ddt = dst + len(dsect)
        extra = struct.pack('<%dI' % ntr, *ttab) + dsect + ddata
    hdr = bytearray(b'JFDI' + struct.pack('<11I', 220 if old else 286, size, 0x10001, 1234567,
                                          0x100000, tt, st, dt, dtt, dst, ddt))
    hdr += b'Synthetic test'.ljust(256, b'\0')
    hdr += struct.pack('<3I', 0, 0, 0)
    assert len(hdr) == hdr_len
    return gzip.compress(bytes(hdr) + body + extra)


def standard_tracks(skip=()):
    tr = {}
    for t in range(160):
        if t in skip:
            continue
        tr[t] = [(word(n, 3, 2, time=n * 40), pattern(t, n, 1024)) for n in range(5)]
    return tr


def e_format_map():
    """A minimal valid ADFS E zone 0 (map) with a correct check byte."""
    m = bytearray(1024)
    m[4:8] = bytes([10, 5, 2, 2])          # log2secsize, spt, heads, density
    m[0] = J.zone_check(m)
    return bytes(m)


def main(outdir):
    os.makedirs(outdir, exist_ok=True)
    tr = standard_tracks(skip=(80, 82, 85))
    # c40 h0: mixed-rate track
    tr[80] = [
        (word(0, 1, 1, F_SLOW), pattern(80, 0, 256)),               # FM 256
        (word(1, 2, 2, F_SLOW), pattern(80, 1, 512)),               # DD 512
        (word(2, 3, 4, F_SLOW), pattern(80, 2, 1024)),              # HD 1024
        (word(3, 3, 2, F_SLOW | F_DATA_CRC), pattern(80, 3, 1024)),  # DD, CRC
    ]
    # c41 h0: duplicate sector 2 with different contents
    tr[82] = [(word(0, 3, 2), pattern(82, 0, 1024)),
              (word(1, 3, 2), pattern(82, 1, 1024)),
              (word(2, 3, 2), pattern(82, 2, 1024)),
              (word(2, 3, 2), pattern(82, 2, 1024, 55)),
              (word(3, 3, 2), pattern(82, 3, 1024))]
    # c42 h1: Read Track dump plus the sectors it contains
    raw = read_track_dump(42, 1)
    tr[85] = [(word(0, 3, 2, F_DO3), struct.pack('<I', len(raw)) + raw)] + \
             [(word(n, 3, 2), pattern(85, n, 1024, 99)) for n in range(5)]
    open(os.path.join(outdir, 'mixed.jfd'), 'wb').write(build(tr))

    tr = standard_tracks()
    tr[0][0] = (tr[0][0][0], e_format_map())
    open(os.path.join(outdir, 'old.jfd'), 'wb').write(build(tr, old=True))

    tr = standard_tracks()
    open(os.path.join(outdir, 'delta.jfd'), 'wb').write(
        build(tr, delta={(10, 3): b'\xAA' * 1024}))


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else '.')
