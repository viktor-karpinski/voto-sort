#!/usr/bin/python3
"""
photo-sort - put a folder of phone photos and videos back in gallery order, safely.

It reads the capture date stored inside each file (EXIF for photos, QuickTime
metadata for videos), then moves every file into a year folder with the date at
the front of its name:

    Slawek/IMG_1234.jpeg  ->  Slawek/2023/2023-05-14 183207 IMG_1234.jpeg
    Slawek/abc-uuid.JPG   ->  Slawek/unknown-date/abc-uuid.JPG   (no date inside)

Only names and folders change. The photo/video data itself is never rewritten.

Commands (run them in this order):
    check  FOLDER              read-only: disk check, read dates, fingerprint every file, build the plan
    apply  RUN [--only NAME]   move files as planned (journaled, resumable, never overwrites)
    dates  RUN                 set each file's Modified + Created date to its capture date
    verify RUN                 re-fingerprint every file and compare with the check
    undo   RUN                 put everything back exactly as it was (names, folders, dates)
    status RUN                 show progress

RUN is the folder `check` creates under ~/photo-sort-runs/ (the path is printed).
"""

import argparse
import calendar
import csv
import ctypes
import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import time

try:
    from PIL import Image
except ImportError:  # sips fallback still works for photos
    Image = None

RUNS_HOME = os.path.expanduser('~/photo-sort-runs')
VERSION = '1.0'
# how to call this tool in the hints it prints: the installed command, or the script path
CMD = 'photo-sort' if os.path.basename(sys.argv[0]) == 'photo-sort' else f'python3 "{os.path.abspath(__file__)}"'
PHOTO_EXT = {'.jpg', '.jpeg', '.png', '.gif', '.heic', '.heif', '.tif', '.tiff', '.webp', '.dng'}
VIDEO_EXT = {'.mov', '.mp4', '.m4v', '.3gp'}
UNKNOWN = 'unknown-date'
DATE_PREFIX = re.compile(r'^\d{4}-\d\d-\d\d (\d{6}|\d\d\.\d\d\.\d\d) ')  # already dated: leave as is
BATCH = 500
FAT_DIR_LIMIT = 65536          # FAT32: max 32-byte entries in one folder
FAT_SAFE_SHARE = 0.80          # refuse to fill a folder past 80% of that
PLAN_FIELDS = ['id', 'src', 'dst', 'size', 'sha256', 'date', 'source', 'orig_mtime', 'orig_crtime']


# ----------------------------------------------------------------- small helpers

def die(msg):
    print(f'\nSTOPPED: {msg}', file=sys.stderr)
    sys.exit(1)


def human(n):
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{n:.1f} {unit}' if unit != 'B' else f'{n} B'
        n /= 1024


def open_journal(path):
    """Open the log for appending; if a crash left a half-written last line, end it first."""
    if os.path.exists(path) and os.path.getsize(path):
        with open(path, 'rb') as f:
            f.seek(-1, os.SEEK_END)
            torn = f.read(1) != b'\n'
        if torn:
            with open(path, 'a') as f:
                fsync_append(f, '')
    return open(path, 'a')


def fsync_append(fh, line):
    fh.write(line + '\n')
    fh.flush()
    os.fsync(fh.fileno())


def keep_awake():
    """Keep the Mac (and its disks) awake while this process runs."""
    try:
        subprocess.Popen(['caffeinate', '-ims', '-w', str(os.getpid())],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        pass


def on_battery():
    try:
        out = subprocess.run(['pmset', '-g', 'batt'], capture_output=True, text=True).stdout
        return "'Battery Power'" in out
    except FileNotFoundError:
        return False


def volume_of(path):
    """Return (mountpoint, device, fstype) for the volume holding path."""
    path = os.path.realpath(path)
    best = ('/', '', '')
    out = subprocess.run(['mount'], capture_output=True, text=True).stdout
    for line in out.splitlines():
        m = re.match(r'^(\S+) on (.+) \(([^,)]+)', line)
        if not m:
            continue
        dev, mnt, fs = m.groups()
        if (path == mnt or path.startswith(mnt.rstrip('/') + '/')) and len(mnt) >= len(best[0]):
            best = (mnt, dev, fs)
    return best


def disk_check(path):
    """Run macOS's read-only disk check on an external volume. Returns (ok, text)."""
    mnt, dev, fs = volume_of(path)
    if mnt == '/' or mnt.startswith('/System/'):
        return True, 'internal disk: skipped'
    print(f'  running disk check on {mnt} ({fs}); macOS briefly unmounts and remounts it ...')
    r = subprocess.run(['diskutil', 'verifyVolume', mnt], capture_output=True, text=True)
    text = (r.stdout + r.stderr).strip()
    if 'Unable to unmount' in text or 'dissented' in text:
        text = ('The disk check could not run because something has the drive open '
                '(a Finder window or Terminal in it, a photo open, Spotlight). Close those and try again.\n\n' + text)
    # diskutil remounts on its own; wait for it so later steps find the folder
    for _ in range(30):
        if os.path.isdir(path):
            break
        time.sleep(1)
    return r.returncode == 0, text


# ----------------------------------------------------------- darwin system calls

_libc = ctypes.CDLL('libc.dylib', use_errno=True)
RENAME_EXCL = 0x00000004


def move_no_overwrite(src, dst):
    """Rename src -> dst; fail (never overwrite) if dst exists. Same volume only."""
    r = _libc.renamex_np(os.fsencode(src), os.fsencode(dst), RENAME_EXCL)
    if r == 0:
        return
    err = ctypes.get_errno()
    if err in (45, 78):  # ENOTSUP / ENOSYS: filesystem lacks RENAME_EXCL -> check, then rename
        if os.path.lexists(dst):
            raise FileExistsError(f'target already exists: {dst}')
        os.rename(src, dst)
        return
    raise OSError(err, os.strerror(err), src)


class _AttrList(ctypes.Structure):
    _fields_ = [('bitmapcount', ctypes.c_ushort), ('reserved', ctypes.c_uint16),
                ('commonattr', ctypes.c_uint32), ('volattr', ctypes.c_uint32),
                ('dirattr', ctypes.c_uint32), ('fileattr', ctypes.c_uint32),
                ('forkattr', ctypes.c_uint32)]


class _Timespec(ctypes.Structure):
    _fields_ = [('tv_sec', ctypes.c_long), ('tv_nsec', ctypes.c_long)]


def set_created(path, ts):
    """Set the file's Created (birth) date, the one Finder shows as 'Date Created'."""
    al = _AttrList(5, 0, 0x00000200, 0, 0, 0, 0)  # ATTR_CMN_CRTIME
    t = _Timespec(int(ts), 0)
    if _libc.setattrlist(os.fsencode(path), ctypes.byref(al), ctypes.byref(t), ctypes.sizeof(t), 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), path)


# ---------------------------------------------------------- reading capture dates

QT_EPOCH = dt.datetime(1904, 1, 1)
EXIF_DATE = re.compile(r'(\d{4})[:\-](\d\d)[:\-](\d\d)[ T](\d\d):(\d\d):(\d\d)')


def parse_local(s):
    m = EXIF_DATE.search(s or '')
    if not m:
        return None
    try:
        return dt.datetime(*map(int, m.groups()))
    except ValueError:
        return None


def photo_date(p):
    if Image is not None:
        try:
            with Image.open(p) as im:
                ex = im.getexif()
                sub = ex.get_ifd(0x8769)
                for tag, src in ((36867, 'exif:DateTimeOriginal'), (36868, 'exif:DateTimeDigitized')):
                    if sub.get(tag):
                        return parse_local(str(sub[tag])), src
                if ex.get(306):
                    return parse_local(str(ex[306])), 'exif:DateTime'
                xmp = im.info.get('XML:com.adobe.xmp') or im.info.get('xmp')
                if isinstance(xmp, bytes):
                    xmp = xmp.decode('utf8', 'ignore')
                if xmp:
                    m = re.search(r'DateCreated[>="]+([0-9T:\-]+)', xmp)
                    if m:
                        return parse_local(m.group(1)), 'xmp:DateCreated'
                return None, 'none'
        except Exception:
            pass  # e.g. HEIC without a plugin: ask macOS
    try:
        out = subprocess.run(['sips', '-g', 'creation', p], capture_output=True, text=True, timeout=30).stdout
        m = re.search(r'creation:\s*(.+)', out)
        if m and parse_local(m.group(1)):
            return parse_local(m.group(1)), 'sips:creation'
    except Exception:
        pass
    return None, 'none'


def _find_atom(f, end, name):
    while f.tell() + 8 <= end:
        start = f.tell()
        size, typ = struct.unpack('>I4s', f.read(8))
        if size == 1:
            size = struct.unpack('>Q', f.read(8))[0]
        elif size == 0:
            size = end - start
        if size < 8:
            return None
        if typ == name:
            return start, size, f.tell()
        f.seek(start + size)
    return None


def video_date(p):
    try:
        with open(p, 'rb') as f:
            end = os.path.getsize(p)
            moov = _find_atom(f, end, b'moov')
            if not moov:
                return None, 'none'
            mstart, msize, mbody = moov
            f.seek(mbody)
            data = f.read(min(msize, 8_000_000))
            # Apple's creationdate is the phone's local time with offset: use the local part
            m = re.search(rb'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)[+-]\d\d:?\d\d', data)
            if m:
                return parse_local(m.group(1).decode()), 'qt:creationdate'
            f.seek(mbody)
            mv = _find_atom(f, mstart + msize, b'mvhd')
            if mv:
                f.seek(mv[2])
                ver = f.read(4)[0]
                secs = struct.unpack('>Q' if ver == 1 else '>I', f.read(8 if ver == 1 else 4))[0]
                if secs:
                    utc = QT_EPOCH + dt.timedelta(seconds=secs)  # stored in UTC
                    return dt.datetime.fromtimestamp(calendar.timegm(utc.timetuple())), 'qt:mvhd(utc->local)'
    except Exception:
        pass
    return None, 'none'


def capture_date(p, ext):
    d, src = (photo_date(p) if ext in PHOTO_EXT else video_date(p))
    if d is None:
        return None, src
    if d.year < 1995 or d > dt.datetime.now() + dt.timedelta(days=1):
        return None, src + '(implausible)'
    return d, src


# ------------------------------------------------------------------ the run files

def run_paths(run):
    return {k: os.path.join(run, v) for k, v in
            (('meta', 'run.json'), ('plan', 'plan.csv'), ('journal', 'journal.log'), ('report', 'check-report.txt'))}


def load_run(run):
    run = os.path.abspath(os.path.expanduser(run))
    p = run_paths(run)
    if not os.path.exists(p['meta']):
        die(f'{run} is not a run folder made by `check`.')
    meta = json.load(open(p['meta']))
    plan = list(csv.DictReader(open(p['plan'], newline='')))
    return run, p, meta, plan


def journal_state(path):
    """Replay the journal -> {id: 'moved' | 'start' | 'undo-start' | 'home'}."""
    state = {}
    if not os.path.exists(path):
        return state
    for line in open(path):
        parts = line.rstrip('\n').split(' ', 2)
        if len(parts) < 2:
            continue  # a torn last line from a crash: ignore it, reconcile from disk
        ev, i = parts[0], parts[1]
        state[i] = {'START': 'start', 'DONE': 'moved', 'UNDO-START': 'undo-start',
                    'UNDO-DONE': 'home'}.get(ev, state.get(i, 'home'))
    return state


def current_path(folder, row, st):
    return os.path.join(folder, row['dst'] if st == 'moved' else row['src'])


def reconcile(folder, plan, jpath):
    """After an interruption, look at the disk to settle any half-recorded move."""
    state = journal_state(jpath)
    byid = {r['id']: r for r in plan}
    fixes = []
    for i, st in state.items():
        if st not in ('start', 'undo-start'):
            continue
        r = byid[i]
        s, d = os.path.join(folder, r['src']), os.path.join(folder, r['dst'])
        se, de = os.path.lexists(s), os.path.lexists(d)
        if de and not se:
            fixes.append(f'DONE {i} recovered')
        elif se and not de:
            fixes.append(f'UNDO-DONE {i} recovered')
        else:
            die(f'cannot tell where file #{i} is (src exists={se}, dst exists={de}):\n  {s}\n  {d}\n'
                'Nothing more was changed. Look at those two paths before going on.')
    if fixes:
        with open_journal(jpath) as fh:
            for line in fixes:
                fsync_append(fh, line)
        print(f'  settled {len(fixes)} move(s) that were in progress when the last run stopped')
    return journal_state(jpath)


def check_folder_ready(folder, meta):
    if not os.path.isdir(folder):
        die(f'{folder} is not there. Is the drive plugged in and mounted?')
    if volume_of(folder)[0] != meta['mountpoint']:
        die('the folder is no longer on the same drive as during `check`.')


# ------------------------------------------------------------------------ check

def fat_entries(name):
    """Directory entries a name needs on FAT32: long-name slots + the short entry."""
    return math.ceil(len(name.encode('utf-16-le')) / 2 / 13) + 1


def cmd_check(a):
    folder = os.path.abspath(os.path.expanduser(a.folder))
    if not os.path.isdir(folder):
        die(f'{folder} is not a folder')
    mnt, dev, fs = volume_of(folder)
    print(f'Folder: {folder}\nDrive:  {mnt} ({fs})\n\nNothing on the drive is changed by `check`.\n')

    disk_ok, disk_txt = (True, 'skipped (--no-disk-check)')
    if not a.no_disk_check:
        disk_ok, disk_txt = disk_check(folder)
        print('  disk check:', 'OK' if disk_ok else 'PROBLEMS FOUND')
        if not disk_ok:
            print(disk_txt)
            die('the disk check reported problems. Fix those first (and back up); nothing was changed.')

    names = sorted(os.listdir(folder))
    media, skipped, subdirs = [], [], []
    for n in names:
        p = os.path.join(folder, n)
        if n.startswith('.'):
            continue
        if os.path.isdir(p):
            subdirs.append(n)
        elif os.path.isfile(p) and not os.path.islink(p):
            ext = os.path.splitext(n)[1].lower()
            (media if ext in PHOTO_EXT | VIDEO_EXT else skipped).append(n)

    total = sum(os.path.getsize(os.path.join(folder, n)) for n in media)
    print(f'\n  {len(media)} photos/videos ({human(total)}) to read and fingerprint ...')
    rows, done_bytes, t0 = [], 0, time.time()
    for i, n in enumerate(media, 1):
        p = os.path.join(folder, n)
        ext = os.path.splitext(n)[1].lower()
        st = os.stat(p)
        h = hashlib.sha256()
        with open(p, 'rb') as f:
            for chunk in iter(lambda: f.read(4 << 20), b''):
                h.update(chunk)
        d, src = capture_date(p, ext)
        rows.append({'name': n, 'size': st.st_size, 'sha256': h.hexdigest(), 'date': d, 'source': src,
                     'orig_mtime': st.st_mtime, 'orig_crtime': getattr(st, 'st_birthtime', '')})
        done_bytes += st.st_size
        if i % 500 == 0 or i == len(media):
            el = time.time() - t0
            rate = done_bytes / el if el else 0
            eta = (total - done_bytes) / rate if rate else 0
            print(f'    {i}/{len(media)}  {human(done_bytes)}  {human(rate)}/s  ~{eta/60:.0f} min left', flush=True)

    # destinations
    taken, plan, collisions = set(), [], 0
    for r in rows:
        d = r['date']
        if d:
            sub = f'{d:%Y}' if a.by == 'year' else f'{d:%Y}/{d:%Y-%m}'
            base = r['name'] if DATE_PREFIX.match(r['name']) else f'{d:%Y-%m-%d %H%M%S} {r["name"]}'
        else:
            sub, base = UNKNOWN, r['name']
        stem, ext = os.path.splitext(base)
        cand, k = base, 2
        while (sub + '/' + cand).lower() in taken or os.path.lexists(os.path.join(folder, sub, cand)):
            cand, k = f'{stem} ({k}){ext}', k + 1
        if cand != base:
            collisions += 1
        if len(cand.encode('utf-16-le')) // 2 > 255:
            die(f'new name too long for the drive: {cand}')
        taken.add((sub + '/' + cand).lower())
        plan.append({'src': r['name'], 'dst': f'{sub}/{cand}', 'size': r['size'], 'sha256': r['sha256'],
                     'date': d.isoformat(sep=' ') if d else '', 'source': r['source'],
                     'orig_mtime': r['orig_mtime'], 'orig_crtime': r['orig_crtime']})
    plan.sort(key=lambda r: r['dst'])  # move oldest first, folder by folder
    for i, r in enumerate(plan, 1):
        r['id'] = str(i)

    # FAT32 folder-size safety
    per = {}
    for r in plan:
        sub = r['dst'].rsplit('/', 1)[0]
        nm = r['dst'].rsplit('/', 1)[1]
        c, e = per.get(sub, (0, 0))
        per[sub] = (c + 1, e + fat_entries(nm) + fat_entries('._' + nm))
    fat = fs == 'msdos'
    src_entries = sum(fat_entries(n) for n in names) + 2  # names already includes the ._ files
    too_full = [s for s, (c, e) in per.items() if fat and e > FAT_DIR_LIMIT * FAT_SAFE_SHARE]

    # report
    L = [f'photo_sort check  {dt.datetime.now():%Y-%m-%d %H:%M}', f'folder: {folder}',
         f'drive:  {mnt} ({fs}, {dev})', f'disk check: {"OK" if disk_ok else "PROBLEMS"}', '',
         f'photos/videos: {len(plan)}  ({human(total)})',
         f'  with a capture date: {sum(1 for r in plan if r["date"])}',
         f'  without (-> {UNKNOWN}/): {sum(1 for r in plan if not r["date"])}',
         f'  name clashes resolved with " (2)": {collisions}',
         f'left where they are: {len(skipped)} other files, {len(subdirs)} subfolders', '',
         'destination folders:']
    for s in sorted(per):
        c, e = per[s]
        L.append(f'  {s:<16} {c:>6} files' + (f'   {e * 100 // FAT_DIR_LIMIT:>3}% of the FAT32 folder limit' if fat else ''))
    if fat:
        L += ['', f'source folder today: ~{src_entries} FAT32 entries '
              f'({src_entries * 100 // FAT_DIR_LIMIT}% of the limit{" - ALREADY OVER" if src_entries > FAT_DIR_LIMIT else ""})']
    if too_full:
        L += ['', f'WARNING: {", ".join(too_full)} would be over {int(FAT_SAFE_SHARE * 100)}% of the FAT32 limit.',
              'Run check again with --by month. `apply` will refuse this plan.']
    if skipped:
        L += ['', 'other files (not moved): ' + ', '.join(skipped[:20]) + (' ...' if len(skipped) > 20 else '')]
    if subdirs:
        L += ['subfolders (not touched): ' + ', '.join(subdirs[:20]) + (' ...' if len(subdirs) > 20 else '')]
    report = '\n'.join(L)

    os.makedirs(RUNS_HOME, exist_ok=True)
    run = os.path.join(RUNS_HOME, f'{re.sub(r"[^A-Za-z0-9_-]+", "_", os.path.basename(folder))}-{dt.datetime.now():%Y%m%d-%H%M%S}')
    os.makedirs(run)
    p = run_paths(run)
    with open(p['plan'], 'w', newline='') as fh:
        w = csv.DictWriter(fh, fieldnames=PLAN_FIELDS)
        w.writeheader()
        w.writerows(plan)
    json.dump({'folder': folder, 'mountpoint': mnt, 'fstype': fs, 'by': a.by, 'created': time.time(),
               'refuse': too_full}, open(p['meta'], 'w'), indent=1)
    open(p['report'], 'w').write(report + '\n\n--- disk check output ---\n' + disk_txt + '\n')
    print('\n' + report)
    print(f'\nRun folder (plan, fingerprints, log): {run}')
    print('Nothing on the drive was changed.')
    first = sorted(per)[0] if per else None
    if first and not too_full:
        print(f'\nNext, a small test batch:\n  {CMD} apply "{run}" --only {first.split("/")[0]}')


# ------------------------------------------------------------------------ apply

def cmd_apply(a):
    run, p, meta, plan = load_run(a.run)
    folder = meta['folder']
    check_folder_ready(folder, meta)
    if meta.get('refuse'):
        die(f'folders {meta["refuse"]} would be too full for FAT32. Run `check` again with --by month.')
    if on_battery() and not a.allow_battery:
        die('the Mac is on battery. Plug it in (or pass --allow-battery).')
    keep_awake()
    state = reconcile(folder, plan, p['journal'])

    todo = [r for r in plan if state.get(r['id'], 'home') == 'home'
            and (not a.only or r['dst'].split('/')[0] == a.only)]
    if not todo:
        print('Nothing left to move' + (f' in {a.only}' if a.only else '') + '.')
        return

    # pre-flight: every source still there, same size, every target free
    for r in todo:
        s, d = os.path.join(folder, r['src']), os.path.join(folder, r['dst'])
        if not os.path.isfile(s):
            die(f'{r["src"]} is missing since `check`. Nothing was changed. Run `check` again.')
        if os.path.getsize(s) != int(r['size']):
            die(f'{r["src"]} changed size since `check`. Nothing was changed. Run `check` again.')
        if os.path.lexists(d):
            die(f'{r["dst"]} already exists. Nothing was changed.')
    print(f'Pre-flight OK: {len(todo)} files to move' + (f' into {a.only}/' if a.only else '') + '.')

    # keep a copy of the plan on the drive too (tiny), so the drive can be restored from either place
    side = os.path.join(folder, '_photo-sort', os.path.basename(run))
    os.makedirs(side, exist_ok=True)
    for k in ('plan', 'meta', 'report'):
        shutil.copy2(p[k], side)

    for sub in sorted({os.path.dirname(r['dst']) for r in todo}):
        os.makedirs(os.path.join(folder, sub), exist_ok=True)
    os.sync()

    moved = 0
    with open_journal(p['journal']) as j:
        for r in todo:
            s, d = os.path.join(folder, r['src']), os.path.join(folder, r['dst'])
            fsync_append(j, f'START {r["id"]}')
            try:
                move_no_overwrite(s, d)
            except Exception as e:
                fsync_append(j, f'FAIL {r["id"]} {e!r}')
                os.sync()
                die(f'moving {r["src"]} failed: {e}\n{moved} files were moved before this; all are logged. '
                    'Run `apply` again to resume, or `undo` to go back.')
            if os.path.lexists(s) or not os.path.isfile(d) or os.path.getsize(d) != int(r['size']):
                os.sync()
                die(f'after moving {r["src"]} the result does not look right. Stopped; run `status`.')
            fsync_append(j, f'DONE {r["id"]}')
            moved += 1
            if moved % BATCH == 0:
                os.sync()
                print(f'  {moved}/{len(todo)} moved', flush=True)
    os.sync()
    shutil.copy2(p['journal'], side)
    os.sync()
    final = journal_state(p['journal'])
    left = sum(1 for r in plan if final.get(r['id'], 'home') != 'moved')
    print(f'Moved {moved} files. {left} still to go in this run.')
    if left:
        print(f'Have a look in Finder, then continue with:\n  {CMD} apply "{run}"')
    else:
        print(f'All moved. Next:\n  {CMD} dates "{run}"')


# ------------------------------------------------------------------- dates/undo

def set_times(path, ts_m, ts_c):
    st = os.stat(path)
    os.utime(path, (st.st_atime, ts_m))
    if ts_c not in ('', None):
        set_created(path, float(ts_c))


def cmd_dates(a):
    run, p, meta, plan = load_run(a.run)
    folder = meta['folder']
    check_folder_ready(folder, meta)
    keep_awake()
    state = reconcile(folder, plan, p['journal'])
    n = 0
    for r in plan:
        if not r['date'] or state.get(r['id']) != 'moved':
            continue
        ts = time.mktime(dt.datetime.fromisoformat(r['date']).timetuple())
        set_times(os.path.join(folder, r['dst']), ts, ts)
        n += 1
        if n % BATCH == 0:
            os.sync()
            print(f'  {n} dated', flush=True)
    os.sync()
    print(f'Set Modified + Created dates on {n} files (files in {UNKNOWN}/ keep theirs).')
    print(f'Next, check every file against its fingerprint:\n  {CMD} verify "{run}"')


def cmd_undo(a):
    run, p, meta, plan = load_run(a.run)
    folder = meta['folder']
    check_folder_ready(folder, meta)
    keep_awake()
    state = reconcile(folder, plan, p['journal'])
    back = [r for r in plan if state.get(r['id']) == 'moved'][::-1]
    print(f'Putting {len(back)} files back ...')
    n = 0
    with open_journal(p['journal']) as j:
        for r in back:
            s, d = os.path.join(folder, r['src']), os.path.join(folder, r['dst'])
            fsync_append(j, f'UNDO-START {r["id"]}')
            try:
                move_no_overwrite(d, s)
                set_times(s, float(r['orig_mtime']), r['orig_crtime'])
            except Exception as e:
                fsync_append(j, f'FAIL {r["id"]} undo {e!r}')
                os.sync()
                die(f'putting back {r["dst"]} failed: {e}. Run `undo` again to continue.')
            fsync_append(j, f'UNDO-DONE {r["id"]}')
            n += 1
            if n % BATCH == 0:
                os.sync()
                print(f'  {n}/{len(back)}', flush=True)
    os.sync()
    # remove the folders we made, only if they are empty apart from macOS clutter
    for sub in sorted({os.path.dirname(r['dst']) for r in plan}, key=len, reverse=True):
        d = os.path.join(folder, sub)
        if os.path.isdir(d) and all(x.startswith('.') for x in os.listdir(d)):
            shutil.rmtree(d)
    os.sync()
    print(f'Put back {n} files with their original names and dates.')


# ---------------------------------------------------------------- verify/status

def cmd_verify(a):
    run, p, meta, plan = load_run(a.run)
    folder = meta['folder']
    check_folder_ready(folder, meta)
    keep_awake()
    state = reconcile(folder, plan, p['journal'])
    bad, t0, done = [], time.time(), 0
    total = sum(int(r['size']) for r in plan)
    for i, r in enumerate(plan, 1):
        path = current_path(folder, r, state.get(r['id'], 'home'))
        if not os.path.isfile(path):
            bad.append(f'MISSING  {path}')
            continue
        h = hashlib.sha256()
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(4 << 20), b''):
                h.update(chunk)
        if h.hexdigest() != r['sha256']:
            bad.append(f'CHANGED  {path}')
        done += int(r['size'])
        if i % 500 == 0 or i == len(plan):
            rate = done / max(time.time() - t0, 1e-6)
            print(f'    {i}/{len(plan)}  ~{(total - done) / rate / 60:.0f} min left', flush=True)
    disk_ok, disk_txt = (True, 'skipped') if a.no_disk_check else disk_check(folder)
    moved = sum(1 for r in plan if state.get(r['id']) == 'moved')
    print(f'\n{len(plan) - len(bad)}/{len(plan)} files identical to the check ({moved} in their new place).')
    print('Disk check:', 'OK' if disk_ok else 'PROBLEMS FOUND\n' + disk_txt)
    for b in bad[:50]:
        print(' ', b)
    if bad or not disk_ok:
        sys.exit(1)
    print('Everything checks out.')


def cmd_status(a):
    run, p, meta, plan = load_run(a.run)
    state = journal_state(p['journal'])
    by = {}
    for r in plan:
        sub = r['dst'].split('/')[0]
        by.setdefault(sub, [0, 0])
        by[sub][0] += 1
        by[sub][1] += state.get(r['id']) == 'moved'
    print(f'folder: {meta["folder"]}')
    for sub in sorted(by):
        print(f'  {sub:<14} {by[sub][1]:>6}/{by[sub][0]} moved')
    loose = [i for i, s in state.items() if s in ('start', 'undo-start')]
    if loose:
        print(f'  {len(loose)} move(s) were in progress when a run stopped; the next command settles them.')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--version', action='version', version=f'photo-sort {VERSION}')
    sp = ap.add_subparsers(dest='cmd', required=True)
    c = sp.add_parser('check', help='read-only survey + fingerprints + plan')
    c.add_argument('folder')
    c.add_argument('--by', choices=['year', 'month'], default='year', help='year folders (default) or year/month')
    c.add_argument('--no-disk-check', action='store_true')
    c = sp.add_parser('apply', help='move files as planned')
    c.add_argument('run')
    c.add_argument('--only', help='just one destination folder, e.g. 2015 or unknown-date')
    c.add_argument('--allow-battery', action='store_true')
    for name in ('dates', 'undo', 'status'):
        sp.add_parser(name).add_argument('run')
    c = sp.add_parser('verify')
    c.add_argument('run')
    c.add_argument('--no-disk-check', action='store_true')
    a = ap.parse_args()
    {'check': cmd_check, 'apply': cmd_apply, 'dates': cmd_dates, 'undo': cmd_undo,
     'verify': cmd_verify, 'status': cmd_status}[a.cmd](a)


if __name__ == '__main__':
    main()
