# voto-sort

**Put phone photos and videos back in the order you took them. Safely.**

When photos travel from a phone to a laptop to a drive, every file's date becomes
the copy date, so the gallery order is gone. Most files still have the real date stored
inside them (and often where they were taken). voto-sort reads that and sorts them:

    IMG_4812.JPG              →  2015/2015-04-26 161220 IMG_4812.JPG
    IMG_3373 2.jpeg           →  2021/2021-07-07 180258 IMG_3373 2.jpeg
    3f2a…-wa.jpeg (no date)   →  unknown-date/3f2a…-wa.jpeg

Only names, folders and file dates change. **The photo and video data is never
rewritten**, every move is logged, and everything can be undone.

[![test](https://github.com/viktor-karpinski/voto-sort/actions/workflows/test.yml/badge.svg)](https://github.com/viktor-karpinski/voto-sort/actions/workflows/test.yml)

Works on **macOS, Linux and Windows**. One file, no extra libraries: it needs only Python 3.9 or newer.

## Install

**macOS and Linux.** Python is already there.

```bash
install -m 755 voto_sort.py ~/.local/bin/voto-sort
```

(`~/.local/bin` has to be on your PATH. Run `voto-sort --version` to check.)

**Windows.** Install Python once, then run the file with `py`:

```powershell
winget install Python.Python.3.12
py voto_sort.py "E:\Phone photos"
```

Use Windows Terminal (built into Windows 11) for the colours and arrow-key menus.

Optional everywhere: with the Pillow library (`python3 -m pip install --user pillow`)
reading is a little faster. Without it, voto-sort reads JPEG, HEIC, PNG and TIFF itself.

## Use it

```bash
voto-sort "/Volumes/MY DRIVE/Photos"
```

Or just `voto-sort`, then drag a folder into the terminal window. It walks you through:

1. **Health check** (recommended): the system checks the drive first (see below).
2. **Reading every file**: fingerprints each file, reads when and where it was taken.
   Shows what's inside: years, videos, screenshots, duplicates, cameras.
3. **How to sort**:
   - **By year**: `2023/…`
   - **By year and month**: `2023/05 May/…`
   - **By event**: photos taken close together get their own folder, e.g.
     `2023/2023-07-02 to 07-04 Lisbon/` for a trip.
   - **By location**: `2023/Lisbon/…`
   - **Just rename**: dates in the names, no new folders.
4. **Extras**: screenshots or videos in their own folders; exact duplicates set
   aside in `Duplicates/` (never deleted).
5. **File names**: `2023-05-14 183207 IMG_1234.jpeg`, `20230514_183207_IMG_1234.jpeg`,
   or keep the original names.
6. **Preview** of the new layout, then a **test batch** that opens in Finder or Explorer.
7. **Sort**, set the file dates, and **verify** every file against its fingerprint.

Press Ctrl-C while sorting to pause safely. Run it again to continue where it stopped.

### Place names

For "by event" and "by location", place names come from
[OpenStreetMap](https://nominatim.openstreetmap.org). voto-sort asks first. Only rough
locations (rounded to about 1 km) are sent, one request per second, and the answers
are cached in `~/.voto-sort/`.

### The drive check on each system

| | How | Needs |
|---|---|---|
| macOS | `diskutil verifyVolume`, with a repair offered if needed | nothing |
| Linux | `fsck.fat -n` / `fsck.exfat -n` / `ntfsfix -n`, read-only | `sudo voto-sort …` |
| Windows | `chkdsk E:`, read-only | a terminal opened as administrator |

Without admin rights on Linux or Windows, voto-sort skips the check and prints the command
to run it yourself. On Linux and Windows it never repairs a drive by itself: it shows the
repair command instead.

### Undo

```bash
voto-sort undo          # pick a run from the list
```

Run logs live in `~/voto-sort-runs/` (small files). Keep them until you're happy:
undo needs them. A copy of each plan and log is also kept in a hidden `.voto-sort/` folder inside the
sorted folder.

## For scripts

```bash
voto-sort scan   FOLDER [--no-health]
voto-sort plan   RUN [--by year|month|event|location|flat] [--names dated|compact|keep]
                     [--screenshots] [--videos] [--duplicates] [--places]
voto-sort apply  RUN [--only FOLDER]
voto-sort dates  RUN
voto-sort verify RUN
voto-sort undo   [RUN]
voto-sort status RUN
voto-sort runs
```

## Safety

- The scan writes nothing to the drive.
- Moves are renames on the same drive: no file is copied or rewritten.
- Every move is logged before and after it happens, so an interruption (unplug,
  crash, sleep) is detected and the run continues exactly where it stopped.
- It never overwrites a file. Name clashes get ` (2)`.
- Every file is checked for size after its move. Changes are flushed to disk every
  500 files.
- **FAT32 drives** can hold only about 65,000 entries in one folder. voto-sort counts
  them and refuses a layout that would fill a folder past 80%.
- **Spotlight** (macOS) can hold a drive open and block the health check. Add the drive to
  System Settings → Spotlight → Search Privacy while sorting.
- **File dates**: "Modified" is set to when the photo was taken everywhere; "Created" too
  on macOS and Windows (Linux has no way to set it).
- The fingerprints (SHA-256) prove afterwards that every file is byte-for-byte
  unchanged. They can also identify files if a drive repair ever recovers them
  under names like `FILE0001.CHK`.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

They build a fake phone dump, sort it, verify it and undo it. GitHub runs them on every
push on Linux, Windows and macOS, and on Linux also on a real FAT32 drive image.
