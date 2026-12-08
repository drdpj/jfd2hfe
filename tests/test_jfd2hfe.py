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
"""Regression tests: python3 -m unittest discover -s tests

Uses synthetic JFDs (tests/make_test_jfd.py), plus any real .jfd files placed
in tests/samples/.  Each generated track is decoded again by jfd2hfe's own
WD1772-style verifier; conversion must report no problems.
"""
import argparse
import glob
import io
import os
import struct
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
sys.path.insert(0, HERE)
import jfd2hfe as J          # noqa: E402
import make_test_jfd as M    # noqa: E402


def convert(path, *args):
    out = tempfile.NamedTemporaryFile(suffix='.hfe', delete=False).name
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = J.main([path, '-o', out] + list(args))
    with open(out, 'rb') as f:
        img = f.read()
    os.unlink(out)
    return rc, buf.getvalue(), img


class Synthetic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        M.main(cls.dir)

    def test_mixed(self):
        rc, log, img = convert(os.path.join(self.dir, 'mixed.jfd'))
        self.assertEqual(rc, 0, log)
        self.assertIn('mixed-rate track', log)
        self.assertIn('rebuilt from Read-Track data', log)
        self.assertEqual(img[:8], b'HXCPICFE')
        self.assertEqual(struct.unpack_from('<H', img, 12)[0], 500)

    def test_v3(self):
        rc, log, img = convert(os.path.join(self.dir, 'mixed.jfd'), '--weak', '8')
        self.assertEqual(rc, 0, log)
        self.assertEqual(img[:8], b'HXCHFEV3')

    def test_old_structure_offset(self):
        # Regression: pre-2.86 JFDs must not have their data offset moved
        # (doing so shifts every sector by 4 bytes: "Disc not understood").
        path = os.path.join(self.dir, 'old.jfd')
        jfd = J.JFD(path)
        self.assertTrue(jfd.old_structure)
        self.assertEqual(jfd.tracks[0][0].data, M.e_format_map())
        self.assertEqual(J.adfs_sanity(jfd)[1], 'ADFS new map (E/F) checks OK')
        rc, log, _ = convert(path)
        self.assertEqual(rc, 0, log)

    def test_delta(self):
        rc, log, _ = convert(os.path.join(self.dir, 'delta.jfd'))
        self.assertEqual(rc, 0, log)
        jfd = J.JFD(os.path.join(self.dir, 'delta.jfd'))
        self.assertEqual(jfd.tracks[10][3].data, b'\xAA' * 1024)


class TailMargin(unittest.TestCase):
    """Over-full tracks keep spare room at the end for real floppies."""

    def build(self, pct):
        secs = [J.Sector.blank(n, 1, 2) for n in range(19)]   # 19 x 256, DD
        for s in secs:
            s.data = bytes([s.num]) * 256
        opts = argparse.Namespace(weak=0, tail_margin=pct)
        notes = []
        tb = J.build_sector_track(79, 0, secs, 250, opts, notes)
        self.assertEqual(J.verify_track(tb, 79, 0, secs, 250), [])
        self.assertEqual(len(tb), J.nominal_cells(250))
        return notes

    def test_default_margin(self):
        notes = self.build(2)
        self.assertTrue(any('squeezed' in x for x in notes), notes)
        self.assertFalse(any('only' in x for x in notes), notes)

    def test_margin_too_big(self):
        notes = self.build(10)
        self.assertTrue(any('asked for 10%' in x for x in notes), notes)


class Geometry(unittest.TestCase):
    """Normal-track shape comes from the common case, not the outliers."""

    @staticmethod
    def disc(tracks):
        return argparse.Namespace(tracks={
            t: [J.Sector.blank(n, sc, 2) for n, sc in secs]
            for t, secs in tracks.items()})

    def test_unflagged_protection_numbers(self):
        # Topologika-style: random high IDs on a few late tracks.
        tracks = {t: [(n, 3) for n in range(5)] for t in range(140)}
        tracks[150] = [(33, 2), (75, 3), (218, 3)]
        tracks[159] = [(n, 3) for n in range(5, 10)]
        self.assertEqual(J.disc_geometry(self.disc(tracks)), (3, 2, range(5)))

    def test_numbered_from_one(self):
        tracks = {t: [(n, 2) for n in range(1, 11)] for t in range(160)}
        tracks[3] = [(n, 2) for n in range(3, 11)]       # partly read
        self.assertEqual(J.disc_geometry(self.disc(tracks)),
                         (2, 2, range(1, 11)))
        out, _, _ = J.plan_track(self.disc(tracks), 3,
                                 (2, 2, range(1, 11)),
                                 argparse.Namespace(strict=False, no_sort=False))
        self.assertEqual([s.num for s in out], list(range(1, 11)))


class Batch(unittest.TestCase):
    def test_zip_and_directory_input(self):
        src = tempfile.mkdtemp()
        out = os.path.join(tempfile.mkdtemp(), 'hfe')
        M.main(src)
        # A JASPP-style archive: discs live in Discs/ alongside artwork.
        with zipfile.ZipFile(os.path.join(src, 'Game F1234500.zip'), 'w') as z:
            z.write(os.path.join(src, 'delta.jfd'), 'Discs/Game F1234501.jfd')
            z.writestr('Art/cover.png', b'not a disc')
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = J.main([src, '-o', out])
        log = buf.getvalue()
        self.assertEqual(rc, 0, log)
        self.assertEqual(sorted(os.listdir(out)),
                         ['Game F1234501.hfe', 'delta.hfe', 'mixed.hfe', 'old.hfe'])
        self.assertIn('4 converted', log)
        with redirect_stdout(io.StringIO()) as buf:
            J.main([src, '-o', out, '--skip-existing'])
        self.assertIn('4 skipped', buf.getvalue())


class Samples(unittest.TestCase):
    def test_samples(self):
        files = glob.glob(os.path.join(HERE, 'samples', '*.jfd'))
        if not files:
            self.skipTest('no tests/samples/*.jfd')
        for f in files:
            with self.subTest(f=os.path.basename(f)):
                rc, log, _ = convert(f)
                self.assertEqual(rc, 0, log)


if __name__ == '__main__':
    unittest.main()
