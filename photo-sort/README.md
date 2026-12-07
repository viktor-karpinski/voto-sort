# photo-sort: put phone photos back in gallery order

When photos go from a phone to a laptop to a drive, every file's date becomes
the copy date, so the gallery order is lost. The real capture date is still
stored inside each photo and video. This tool reads it and turns

    Slawek/IMG_1234.jpeg   ->  Slawek/2023/2023-05-14 183207 IMG_1234.jpeg
    Slawek/abc-123.JPG     ->  Slawek/unknown-date/abc-123.JPG   (no date inside)

Only names, folders and file dates change. **The photo/video data itself is
never rewritten**, and every step can be undone.

## Install (once per Mac)

    install -m 755 photo_sort.py ~/.local/bin/photo-sort
    photo-sort --version

`~/.local/bin` must be on your PATH (it is on this Mac). To update, run the
same `install` line again with the new `photo_sort.py`.

## Steps

Before a drive's first run, add it to **System Settings → Spotlight → Search
Privacy**. Otherwise Spotlight holds the drive open and the disk check can't
run. This also keeps the drive quiet while files are moved. Remove it again
when you're done if you want Finder search on that drive.

Plug the Mac into power. Close any Finder window showing the drive.

    photo-sort check  "/Volumes/VERBATIM SD/Slawek"

Read-only. Runs macOS's disk check, reads every capture date, records a
fingerprint (SHA-256) of every file and builds the plan. It prints a report and a
**run folder** under `~/photo-sort-runs/`. Use that run folder in the commands
below.

    photo-sort apply  RUN --only 2015    # small test batch, check it in Finder
    photo-sort apply  RUN                # the rest
    photo-sort dates  RUN                # set Modified + Created to the capture date
    photo-sort verify RUN                # every file must match its fingerprint + disk check

If anything looks wrong at any point:

    photo-sort undo   RUN                # everything back: names, folders, dates
    photo-sort status RUN

## Safety built in

- `check` writes nothing to the drive and stops if the disk check finds problems.
- `apply` re-checks every file first and stops if anything changed since `check`.
  It refuses to run on battery (`--allow-battery` to override) and keeps the
  Mac awake while it works.
- Each move is written to a log on the Mac **before** and **after** it happens, so an
  interrupted run (unplug, crash, sleep) picks up exactly where it stopped. Just
  run the same command again. A copy of the plan and log also goes into
  `_photo-sort/` inside the folder.
- Never overwrites: if a target name exists, it stops. Two different photos that
  would get the same name get " (2)" instead.
- Changes are flushed to disk every 500 files, and each moved file is checked for size.
- Stops at the first error instead of guessing.
- FAT32 drives can only hold about 65,000 entries in one folder. `check` counts
  them and `apply` refuses a plan that would fill a folder past 80%. If one year
  is that big, run `check ... --by month` to get `2023/2023-05/` folders.
- With the fingerprints, files can be identified even if a folder is ever
  damaged and the disk repair tool recovers them under names like `FILE0001.CHK`.

## Using it on other folders and drives

Point `check` at any folder: `iphone7`, `latets-photos`, etc. Only photos and
videos directly inside that folder are moved. Other files and existing
subfolders are left alone. Running it again on a sorted folder does nothing.

## Notes

- Needs Python 3 with Pillow (`python3 -m pip install --user pillow`). Without
  Pillow it falls back to macOS's `sips`, which is slower.
- FAT32 stores file times in 2-second steps, so Finder may show 18:32:06 for a
  photo named 183207. The name has the exact time.
- The run folders in `~/photo-sort-runs/` are small. Keep them until you are
  happy, because `undo` needs them.
