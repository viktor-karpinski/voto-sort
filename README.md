# voto-sort

English · [Deutsch](README.de.md) · [Polski](README.pl.md) · [Slovenčina](README.sk.md)

Your phone photos, back in the order you took them.

macOS · Linux · Windows · one file · no dependencies &nbsp; [![test](https://github.com/viktor-karpinski/voto-sort/actions/workflows/test.yml/badge.svg)](https://github.com/viktor-karpinski/voto-sort/actions/workflows/test.yml)

<img src="docs/scan.svg" alt="voto-sort reading a folder: drive check, progress bar, photos per year">

Copy photos from a phone to a laptop to a drive, and every file ends up dated the day it was copied.
The real date is still inside each file. voto-sort reads it and sorts by it:

```
IMG_4812.JPG     →  2015/2015-04-26 161220 IMG_4812.JPG
IMG_1056.jpeg    →  2023/2023-07-02 to 07-04 Lisbon, Portugal/2023-07-04 143000 IMG_1056.jpeg
3f2a…-wa.jpeg    →  unknown-date/3f2a…-wa.jpeg
```

## Sort by

| | |
|---|---|
| Year | `2023/…` |
| Year and month | `2023/05 May/…` |
| Event | `2023/2023-07-02 to 07-04 Lisbon, Portugal/…` |
| Location | `2023/Lisbon/…` |
| Just rename | dates in the names, no new folders |

Screenshots and videos can get their own folders, and exact duplicates go to one side.
Place names come from OpenStreetMap, and only if you say yes.

<img src="docs/sort.svg" alt="voto-sort planning, previewing, sorting and verifying">

## Merge folders

Got a folder per old phone? Merge them into one:

```bash
voto-sort -m "/Volumes/MY DRIVE/iphone5" "/Volumes/MY DRIVE/iphone11" "/Volumes/MY DRIVE/latest"
```

Everything inside, subfolders too, ends up in one sorted folder. That's a new `Photos` next to them,
one of them, or any name you give (`--into FOLDER`). Copies that appear in more than one folder go to `Duplicates/`.
The emptied folders are removed at the end. Anything else is left alone.

## Safe

- Only names, folders and file dates change. Photo data is never rewritten.
- Nothing is overwritten or deleted.
- Every move is logged. Unplug the drive halfway and it picks up where it stopped.
- It sorts a small test batch first, then checks every file against its fingerprint.
- It checks the drive before and after, and knows FAT32's per-folder limit.
- `voto-sort undo` puts everything back.

## Install

macOS · Linux

```bash
install -m 755 voto_sort.py ~/.local/bin/voto-sort
```

Windows

```powershell
winget install Python.Python.3.12
py voto_sort.py "E:\Phone photos"
```

Needs Python 3.9 or newer. macOS already has it.

## Use

```bash
voto-sort "/Volumes/MY DRIVE/Photos"
```

Or run `voto-sort` and drag a folder in. `↑↓` move · `enter` pick · `space` tick · `ctrl-c` pause.

The drive check needs admin rights on Linux (`sudo`) and Windows (administrator terminal).
Without them it's skipped, and you get the command to run it yourself.

## Commands

The wizard does all of this for you. These are the same steps one at a time, for scripts:

```
voto-sort scan   FOLDER [FOLDER ...] [--into FOLDER] [--no-health]
voto-sort plan   RUN [--by year|month|event|location|flat] [--names dated|compact|keep]
                     [--screenshots] [--videos] [--duplicates] [--places]
voto-sort apply  RUN [--only FOLDER]
voto-sort dates  RUN
voto-sort verify RUN
voto-sort undo   [RUN]
voto-sort status RUN
voto-sort runs
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Every push is tested on Linux, Windows and macOS, on Python 3.9 to 3.15, and on a FAT32 drive image.

---

Made by [Viktor Karpiński](https://github.com/viktor-karpinski)
