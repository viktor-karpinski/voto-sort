# voto-sort

**Your phone photos, back in the order you took them.**

macOS · Linux · Windows · one file · no dependencies &nbsp; [![test](https://github.com/viktor-karpinski/voto-sort/actions/workflows/test.yml/badge.svg)](https://github.com/viktor-karpinski/voto-sort/actions/workflows/test.yml)

<img src="docs/scan.svg" alt="voto-sort reading a folder: drive check, progress bar, photos per year">

Copied from phone to laptop to drive, every photo's date becomes the copy date.
voto-sort reads the real one from inside each file and sorts by it:

```
IMG_4812.JPG     →  2015/2015-04-26 161220 IMG_4812.JPG
IMG_1056.jpeg    →  2023/2023-07-02 to 07-04 Lisbon, Portugal/2023-07-04 143000 IMG_1056.jpeg
3f2a…-wa.jpeg    →  unknown-date/3f2a…-wa.jpeg
```

## Sort by

| | |
|---|---|
| **Year** | `2023/…` |
| **Year and month** | `2023/05 May/…` |
| **Event** | `2023/2023-07-02 to 07-04 Lisbon, Portugal/…` |
| **Location** | `2023/Lisbon/…` |
| **Just rename** | dates in the names, no new folders |

Extras: screenshots and videos in their own folders, exact duplicates set aside.
Place names come from OpenStreetMap, only if you say yes.

<img src="docs/sort.svg" alt="voto-sort planning, previewing, sorting and verifying">

## Safe

- Only names, folders and file dates change. **Photo data is never rewritten.**
- Never overwrites, never deletes.
- Every move is logged. Unplug mid-run and it continues where it stopped.
- A test batch first, then every file is checked against its fingerprint.
- Drive check before and after. Knows the FAT32 folder limit.
- `voto-sort undo` puts everything back.

## Install

**macOS · Linux**

```bash
install -m 755 voto_sort.py ~/.local/bin/voto-sort
```

**Windows**

```powershell
winget install Python.Python.3.12
py voto_sort.py "E:\Phone photos"
```

## Use

```bash
voto-sort "/Volumes/MY DRIVE/Photos"
```

Or run `voto-sort` and drag a folder in. `↑↓` move · `enter` pick · `space` tick · `ctrl-c` pause.

### Merge folders

```bash
voto-sort -m "/Volumes/MY DRIVE/iphone5" "/Volumes/MY DRIVE/iphone11" "/Volumes/MY DRIVE/latest"
```

Everything inside them, subfolders too, goes into one sorted folder: a new `Photos` next to them,
or one of them (you pick, or `--into FOLDER`). Exact copies across all of them go to `Duplicates/`,
nothing is deleted. Folders the merge empties are removed at the end; anything else stays as it is
(other files, folders that were empty already, app libraries like a Photos library, recycle bins).
Same safety steps as a normal sort, and one undo puts every file back in its old folder.

The drive check needs admin rights on Linux (`sudo`) and Windows (administrator terminal).
Without them it's skipped, with the command to run it yourself.

## Commands

```
voto-sort scan   FOLDER [--no-health]
voto-sort scan   FOLDER FOLDER ... [--into FOLDER]      (a merge)
voto-sort plan   RUN [--by year|month|event|location|flat] [--names dated|compact|keep]
                     [--screenshots] [--videos] [--duplicates] [--places]
voto-sort apply  RUN [--only FOLDER]
voto-sort dates  RUN
voto-sort verify RUN
voto-sort undo   [RUN]
voto-sort runs
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Run on every push on Linux, Windows, macOS, and a FAT32 drive image.
