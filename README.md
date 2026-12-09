# jfd2hfe

Converts ADFFS **JFD** floppy images (as distributed by
[JASPP](https://forums.jaspp.org.uk)) into **HFE** bitstream images for
FlashFloppy / HxC Gotek drives, so protected Archimedes software can be used
on real machines. The protection "glitches" that ADFFS recorded (CRC errors,
missing sectors, over-full tracks and so on) are recreated physically on the
emulated disc, so the original, unpatched game sees the same errors it would
from its original floppy.

Pure Python 3.8+, no dependencies. Linux, macOS or Windows.

## Quick start

The easiest way is with [uv](https://docs.astral.sh/uv/):

```
uvx jfd2hfe@latest "Game (1991) (Publisher) F1234501.jfd"
```

This writes `Game (1991) (Publisher) F1234501.hfe` next to the input.
`@latest` makes uv check PyPI for a newer release each time, so you never need
to update anything. uv also fetches a suitable Python if you don't have one.

Alternatively:

* **Install it as a command** (then just type `jfd2hfe ...`):
  ```
  uv tool install jfd2hfe
  uv tool upgrade jfd2hfe        # whenever you want the latest
  ```
  (`pipx install jfd2hfe` or `pip install jfd2hfe` work too.)
* **Run the very latest code from GitHub**, including unreleased changes:
  ```
  uvx --refresh --from git+https://github.com/drdpj/jfd2hfe jfd2hfe ...
  ```

Without uv, download `jfd2hfe.py` (or clone the repository) and run it with
any Python 3.8 or later:

```
python3 jfd2hfe.py "Game (1991) (Publisher) F1234501.jfd"
```

`jfd2hfe --version` shows which version you have. The examples below use
`jfd2hfe`; substitute whichever form you use.

## Converting a whole collection at once

JASPP releases are `.zip` archives with the disc images under `Discs/`, next
to artwork and manuals. jfd2hfe reads the JFDs **straight out of the zips**
(nothing is extracted), and given a directory it searches it recursively. So
for a collection of downloaded archives:

```
jfd2hfe -o ~/gotek ~/Downloads/JASPP
```

* Every `.jfd` inside every `.zip`, and every loose `.jfd`, anywhere under
  `~/Downloads/JASPP` is converted into `~/gotek/`, with the disc's own name
  plus `.hfe` (e.g. `Fire & Ice (1995) (Warner Interactive Entertainment)
  F1015401.hfe`). Artwork, manuals etc. are ignored.
* Inputs can be mixed: `jfd2hfe -o out a.zip b.jfd somedir/`
* Add `--skip-existing` to re-run after downloading more games: discs that
  are already converted are skipped.
* Without `-o`, each `.hfe` is written next to its `.zip` / `.jfd`.

At the end you get a summary:

```
57 converted, 0 with verify problems, 0 failed
```

followed by the names of any disc that had **verify problems** (the generated
bitstream didn't read back as the JFD says it should) or **failed** (couldn't
be converted). Either is worth reporting, along with the converter's output
for that disc. The exit status is non-zero if anything went wrong, so the
tool can be scripted.

For each disc the converter also lists what it recreated, for example:

```
Fire & Ice (1995) (Warner Interactive Entertainment) F1015401.jfd
  JFD v2.17, F0010154 disc 1 of 2, "Fire & Ice (1995) ..."; DD, 5 x 1024 byte sectors, write-protected
  ADFS new map (E/F) checks OK
  c79 h0: 19 x 256-byte DD sectors (2,3,...,19,1), 19 sectors squeezed onto track (gap3=10)
  c79 h1: s0/1024 ID-CRC
  c80 h0: marked as protection
  c80 h1: s0/16384 HD DATA-CRC, s0: 16384-byte sector, 12294 bytes fit on the track (oversize read -> CRC error)
  -> ...F1015401.hfe: HFE v1, 81 cylinders, 500 kbit/s, verified
```

### Options

| Option | Meaning |
|---|---|
| `-o PATH` | Output directory (created if needed), or an `.hfe` file name when converting a single disc |
| `--skip-existing` | Don't redo discs whose `.hfe` already exists |
| `--hfe-version 3` | Write HFE v3 instead of v1 |
| `--weak N` | Make the last N bytes of each data-CRC-error sector weak (implies v3); see below |
| `--tail-margin PCT` | Spare room (% of a revolution) kept after the last sector on over-full tracks, for writing real floppies (default 2, max 10; 0 = as tightly packed as the original) |
| `--strict` | Write only what the JFD contains; don't format unread sectors/tracks |
| `--writable` | Mark the image writable even if the JFD is flagged write-protected |
| `--cylinders N` | Force the number of cylinders |
| `--no-sort` | Never reorder protected sectors by their recorded time |

## Using the images

* **Gotek / FlashFloppy:** copy the `.hfe` files to the USB stick. Multi-disc
  games are swapped as usual. Some discs use cylinder 80 (one beyond the
  normal 80 tracks), which FlashFloppy handles from the HFE header.
* **Arculator:** load with *Disc → Change drive 0:...* (pick `.hfe`). Under
  a Wayland desktop, start Arculator with
  `GDK_BACKEND=x11 SDL_VIDEODRIVER=x11` or its right-click menu won't
  appear.
* Run the game from **disc 1**. Later discs are often data-only (e.g. Fire &
  Ice disc 2 has no `!Run`); the game asks for them. See
  [Troubleshooting](#troubleshooting) if a game ignores a disc.

## Troubleshooting

**The game ignores the disc, beeps, or can't find its files, but the drive
doesn't move.** Many games from before about 1992 assume the machine booted
from floppy, so ADFS is the *current* filing system. They use commands such as
`*MOUNT 0` or paths like `:0.$.FILE`, which go to whatever filing system is
current. If your machine boots from IDEFS, SCSIFS, a network etc., those go
to the wrong device. For example, E-Type just beeps at "PLEASE INSERT A
TRACKS DISC" and the drive never moves. Start such games from the command
line (F12) as if booting from the floppy:

```
*ADFS
*MOUNT 0
*EXEC !BOOT
```

(or `*RUN` the game's `!Run` instead of `*EXEC !BOOT`). An original floppy
behaves the same, so this is not a conversion problem.

**Multi-disc games:** run the game from disc 1. Later discs are often
data-only (they may have an application folder with no `!Run`). When the game
asks for the next disc, change images on the Gotek. Then click or press a key
as the game asks: most games don't notice a disc change on their own.
FlashFloppy's display keeps showing the last cylinder until the game reads
the new disc.

**Something still fails:** try the same `.jfd` under ADFFS on the same
machine. If it works there and the `.hfe` doesn't, please open an issue with
the converter's output for that disc.

## Writing real floppies

The HFE images can be written straight to a floppy with Greaseweazle; no
conversion to SCP is needed. Use DD (720K) discs. Some protected discs use
cylinder 80, so write cylinders 0-80 (check first that your drive can reach
it with `gw seek 80`):

```
gw write --tracks=c=0-80:h=0-1 --erase-empty "Game F1234501.hfe"
```

Greaseweazle starts each track at the index pulse and stops at the next one.
So the converter keeps 2% of every track spare after the last sector, which
covers drives spinning up to about 2% fast. Without that spare room, Fire &
Ice's over-full protection track wrote with its last sector cut short
(disc error &22). Change it with `--tail-margin PCT`. A bigger margin suits a
fast or worn drive. `--tail-margin 0` packs tracks as tightly as the
original, which is fine for a Gotek. If a track can't be given the margin
asked for, the converter uses its tightest layout and says how much spare it
managed.

A disc error on an *ordinary* track (5 sectors on an E-format disc, nowhere
near cylinder 79/80) is usually the media or the drive heads, not the image:
clean the heads and try again. To check a disc, read it back with `gw read`
and boot the `.scp` in Arculator.

## Self-test

```
python3 -m unittest discover -s tests
```

This uses synthetic JFDs (`tests/make_test_jfd.py`): mixed FM/DD/HD tracks,
duplicate sectors, Read-Track dumps, delta sectors, pre-2.86 structure, and
zip/directory batch input. To also run real discs through it, drop `.jfd` files into
`tests/samples/` (git-ignored).

## Why this isn't just a format conversion

A JFD is not a bitstream. It records what the floppy controller **returned**
for each sector the game read while it was imaged, errors included, and
ADFFS replays those results in software. To get the same behaviour from a real
WD1772/82C711 reading a Gotek, each recorded result has to be turned back into
the physical feature that causes it:

| JFD record | ADFFS returns | HFE contains |
|---|---|---|
| normal sector | data | ID + data, good CRCs |
| data CRC error (`&20`) | recorded bytes + error &22 | recorded bytes, data CRC deliberately wrong |
| ID CRC error (`&10`) | error &23 | ID field with a deliberately wrong CRC |
| sector not found (`&40`) | error &10 | the sector is left out (track left unformatted if nothing else is on it) |
| duplicate sector IDs | the copies alternate | every copy written to the track |
| more sectors than fit | – | gaps squeezed (index mark dropped, then gap2 shortened), keeping 2% of the revolution spare at the end so the track survives being written to a real floppy; if they still don't fit, the track is lengthened, so the Gotek "spins" it slightly slower |
| oversize sector (ID size > track) | the long read, including gap bytes | ID with the claimed size; recorded stream written to the end of the track, so the CRC can never be reached |
| FM / DD / HD sectors (density 1/2/4) | – | each sector at its own data rate, **including mixed-rate tracks** |
| DiscOp 3 Read Track dump (`&100000`) | the raw dump | track rebuilt from the dump (missing-clock A1/C2 sync marks restored), checked against the sector records |
| delta (user-saved) sectors | merged | merged |
| "slow" sector (`&80`) | delays | nothing needed: real hardware is slow anyway |

The image runs at the highest data rate the disc uses (250 or 500 kbit/s).
Slower encodings have their cells stretched, so the flux timing is identical.

Sectors the game never read are **filled in blank** on normal tracks, and on
tracks whose only oddity is a data CRC error, so the disc is fully formatted
and writable. This matches ADFFS ≥ 2.86, which treats unread sectors as blank.
Tracks with missing or bad-ID sectors, duplicates, or odd shapes are written
exactly as recorded. `--strict` turns all filling off.

### HFE version

* **v1** (`HXCPICFE`) by default. Everything a JFD records can be expressed
  in v1. (HFE "v2" was an experimental SD-HxC-only variant; FlashFloppy
  treats it as v1.)
* **v3** (`HXCHFEV3`) with `--hfe-version 3`, or automatically with
  `--weak N`. That option makes the last N bytes of each data-CRC-error
  sector *weak* (random on every read), as many real "bad sector"
  protections were. It is off by default because the JFD cannot say whether
  the sector was weak, and ADFFS returns fixed bytes.

## Verification

Each generated track is decoded again WD1772-style, and every sector record
in the JFD must read back with the recorded result (data, CRC status, or
absence). Output ends in `verified` or `N VERIFY PROBLEMS`.

The converted samples were also checked with Greaseweazle's independent
decoder (`gw convert`, and its IBM codec at FM-125/MFM-250/MFM-500). They all
mount in Arculator (emulated WD1772). On a real A5000 (82C711, RISC OS
3.11) with a FlashFloppy Gotek, Fire & Ice (the most heavily protected
sample) and the four-disc E-Type Compendium both boot and play from the
converted images.

For ADFS discs, track 0 is also checked against the free-space map (new-map
zone check byte, or the old-map root directory). The converter stops with an
error if the data looks misaligned.

## Limits (inherent to JFD)

* A JFD holds only the controller's *results*, not timing. Speed-variation
  protections (e.g. Copylock-style long/short bitcells within a sector) are not
  in the JFD, so they can't be recreated.
* Sector positions: the imager only *estimates* a time for each sector
  (`sector × 200 / spt`), so protections that measure angular position
  between sectors are recreated only approximately.
* If a game read a sector more than once and got different data (weak bits),
  the JFD keeps one copy. See `--weak`.
* JFD boot scripts (`!Obey`, stored inside the JFD) often patch the game
  under ADFFS (e.g. removing disc-check prompts, or `ADFEmulateFDC 710`).
  These are not part of the disc. On real hardware the original, unpatched
  code runs, which is the point. But a game that ADFFS patched for some
  other reason (e.g. StrongARM fixes) behaves as it did originally.

## File format notes

The JFD layout was taken from ADFFS 2.88 sources (`file_types/JFD_struct`,
`file_types/JFD`, `adfs/discop`, `!ADFFS.imaging.imageJFD2`) and is
summarised at the top of `jfd2hfe.py`. Gotchas:

* Header offsets are +4 from the `#set` constants (the `JFDI` magic comes first).
* JFDs older than 2.86 have a spare word at the end of the sector table.
  ADFFS adjusts its in-memory pointers for it, but the data still starts at
  the header's data offset. Do **not** subtract 4 from the file offset: that
  shifts every sector by 4 bytes, and ADFS then reports "Disc not understood".
* Track index = cylinder × 2 + head; up to 166 entries (cylinders 80–82 are
  "extended" tracks, used by some protections, e.g. Fire & Ice).

## Releasing

Bump `__version__` near the top of `jfd2hfe.py`, push, then create a GitHub
release tagged `v<version>` (e.g. `v1.1.0`). The
[publish workflow](.github/workflows/publish.yml) runs the tests, checks the
tag matches `__version__`, and uploads to PyPI.

## Licence

Copyright (C) 2026 DanielJ

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version. See [LICENSE](LICENSE).

The JFD format was worked out from the ADFFS sources. ADFFS and JFD are
by Jon Abbott / JASPP. This project is not affiliated with them. No disc
images are included: get them from JASPP.
