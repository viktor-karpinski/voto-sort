"""End-to-end test: build a fake phone dump, sort it, check it, undo it.

Runs on macOS, Linux and Windows with only the Python standard library:
    python -m unittest discover -s tests -v
"""
import datetime as dt
import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, '..', 'voto_sort.py')
sys.path.insert(0, os.path.join(HERE, '..'))


# ---------------------------------------------------------------- fake files

def _tiff(model, when=None, gps=None, comment=None, sub_dates=(), ifd0_dates=()):
    """A minimal big-endian EXIF (TIFF) block, written by hand."""
    def ifd(entries, start):
        # entries: (tag, type, count, payload bytes); payload > 4 bytes goes after the table
        table, extra = b'', b''
        data_at = start + 2 + 12 * len(entries) + 4
        for tag, typ, count, payload in entries:
            if len(payload) <= 4:
                table += struct.pack('>HHI', tag, typ, count) + payload.ljust(4, b'\0')
            else:
                table += struct.pack('>HHII', tag, typ, count, data_at + len(extra))
                extra += payload + (b'\0' if len(payload) % 2 else b'')
        return struct.pack('>H', len(entries)) + table + b'\0\0\0\0' + extra

    def ascii_(s):
        b = s.encode() + b'\0'
        return (2, len(b), b)

    def rationals(vals):
        return (5, len(vals), b''.join(struct.pack('>II', int(v * 100), 100) for v in vals))

    sub_entries = []
    if when:
        sub_entries.append((36867,) + ascii_(when.strftime('%Y:%m:%d %H:%M:%S')))
    if comment:
        c = b'ASCII\0\0\0' + comment.encode()
        sub_entries.append((0x9286, 7, len(c), c))
    sub_entries += [(tag,) + ascii_(text) for tag, text in sub_dates]  # e.g. (36868, '2019:05:05 10:00:00')
    sub_entries.sort()
    gps_entries = []
    if gps:
        def dms(v):
            v = abs(v)
            d = int(v)
            m = int((v - d) * 60)
            return [d, m, round(((v - d) * 60 - m) * 60, 2)]
        gps_entries = [(1,) + ascii_('N' if gps[0] >= 0 else 'S'), (2,) + rationals(dms(gps[0])),
                       (3,) + ascii_('E' if gps[1] >= 0 else 'W'), (4,) + rationals(dms(gps[1]))]

    # lay out: header(8) | IFD0 | ExifIFD | GPS IFD
    ifd0_entries = ([(272,) + ascii_(model)] if model else []) + [(tag,) + ascii_(t) for tag, t in ifd0_dates]
    n0 = len(ifd0_entries) + (1 if sub_entries else 0) + (1 if gps_entries else 0)
    probe = ifd(ifd0_entries + [(0x8769, 4, 1, b'\0' * 4)] * (n0 - len(ifd0_entries)), 8)
    sub_at = 8 + len(probe)
    sub = ifd(sub_entries, sub_at) if sub_entries else b''
    gps_at = sub_at + len(sub)
    gpsb = ifd(gps_entries, gps_at) if gps_entries else b''
    if sub_entries:
        ifd0_entries.append((0x8769, 4, 1, struct.pack('>I', sub_at)))
    if gps_entries:
        ifd0_entries.append((0x8825, 4, 1, struct.pack('>I', gps_at)))
    ifd0_entries.sort()
    return b'MM\0*' + struct.pack('>I', 8) + ifd(ifd0_entries, 8) + sub + gpsb


def jpeg(path, when=None, gps=None, model='iPhone 11', comment=None, salt=b'', sub_dates=(), ifd0_dates=()):
    exif = b'Exif\0\0' + _tiff(model, when, gps, comment, sub_dates, ifd0_dates)
    app1 = b'\xff\xe1' + struct.pack('>H', len(exif) + 2) + exif
    with open(path, 'wb') as f:
        f.write(b'\xff\xd8' + app1 + b'\xff\xd9' + salt)


def mov(path, when):
    def atom(t, b):
        return struct.pack('>I4s', 8 + len(b), t) + b
    meta = when.strftime('%Y-%m-%dT%H:%M:%S+0200').encode()
    with open(path, 'wb') as f:
        f.write(atom(b'ftyp', b'qt  ' + bytes(4)) + atom(b'mdat', os.urandom(2000)) + atom(b'moov', atom(b'meta', meta)))


def write(path, text):
    with open(path, 'w') as f:
        f.write(text)


def sha(path):
    with open(path, 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()


# ---------------------------------------------------------------- the tests

class Dump:
    """A fake phone dump in a temp folder (or on VOTO_TEST_DIR), and a way to run the tool on it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, 'home')
        # VOTO_TEST_DIR: put the photos on another drive, e.g. a mounted FAT32 image
        self.drive = tempfile.TemporaryDirectory(dir=os.environ.get('VOTO_TEST_DIR') or None)
        self.photos = os.path.join(self.drive.name, 'Phone Dump')
        os.makedirs(self.home)
        os.makedirs(self.photos)
        p = lambda n: os.path.join(self.photos, n)
        t = dt.datetime(2019, 3, 1, 12)
        for i in range(12):
            jpeg(p(f'IMG_{1000 + i}.JPG'), t + dt.timedelta(days=40 * i), (50.06, 19.94), salt=bytes([i]))
        jpeg(p('IMG_1003 2.JPG'), t + dt.timedelta(days=120), (50.06, 19.94), salt=bytes([3]))  # duplicate
        jpeg(p('IMG_2000.PNG.jpg'), dt.datetime(2021, 5, 2, 9), model='', comment='Screenshot', salt=b'x')
        jpeg(p('received.jpg'), None, model='', salt=b'y')  # no date
        mov(p('IMG_3000.MOV'), dt.datetime(2020, 7, 4, 18, 30))
        write(p('notes.txt'), 'left alone')
        self.before = {n: sha(p(n)) for n in self.listing()}
        self.mtimes = {n: os.stat(p(n)).st_mtime for n in self.listing()}
        self.env = dict(os.environ, HOME=self.home, USERPROFILE=self.home, NO_COLOR='1',
                        PYTHONIOENCODING='utf-8')

    def tearDown(self):
        self.drive.cleanup()
        self.tmp.cleanup()

    def listing(self):
        return [n for n in os.listdir(self.photos) if not n.startswith('.')]

    def run_tool(self, *args, code=0):
        r = subprocess.run([sys.executable, TOOL] + list(args), env=self.env, capture_output=True,
                           text=True, encoding='utf-8', errors='replace', stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, code, f'{args} gave {r.returncode}:\n{r.stdout}\n{r.stderr}')
        return r.stdout + r.stderr

    def sorted_run(self, *plan_args):
        """Scan, plan by year and move everything. Returns the run folder."""
        self.run_tool('scan', self.photos, '--no-health')
        run = self.the_run()
        self.run_tool('plan', run, '--by', 'year', *plan_args)
        self.run_tool('apply', run, '--allow-battery')
        return run

    def plan_rows(self, run):
        import csv
        with open(os.path.join(run, 'plan.csv'), newline='', encoding='utf-8') as f:
            return list(csv.DictReader(f))

    def edit_meta(self, run, **changes):
        path = os.path.join(run, 'run.json')
        with open(path, encoding='utf-8') as f:
            meta = json.load(f)
        meta.update(changes)
        for k, v in changes.items():
            if v is None:
                meta.pop(k)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(meta, f)
        return meta

    def the_run(self):
        runs = os.path.join(self.home, 'voto-sort-runs')
        return os.path.join(runs, sorted(os.listdir(runs))[-1])

    def files_now(self):
        out = {}
        for root, dirs, files in os.walk(self.photos):
            dirs[:] = [d for d in dirs if not d.startswith('.')]
            for n in files:
                if n.startswith('.'):  # macOS adds hidden ._ companions on FAT drives
                    continue
                rel = os.path.relpath(os.path.join(root, n), self.photos).replace(os.sep, '/')
                out[rel] = os.path.join(root, n)
        return out


class EndToEnd(Dump, unittest.TestCase):
    def test_sort_verify_undo(self):
        out = self.run_tool('scan', self.photos)
        if os.environ.get('VOTO_EXPECT_FS'):  # on a test drive: the right file system was seen
            import voto_sort as v
            self.assertEqual(v.volume_of(self.photos)[2], os.environ['VOTO_EXPECT_FS'], out)
        run = self.the_run()
        self.run_tool('plan', run, '--by', 'year', '--screenshots', '--duplicates')
        self.run_tool('apply', run, '--allow-battery')
        self.run_tool('dates', run)
        self.run_tool('verify', run, '--no-health')

        now = self.files_now()
        self.assertIn('2019/2019-03-01 120000 IMG_1000.JPG', now)
        self.assertIn('2020/2020-07-04 183000 IMG_3000.MOV', now)
        self.assertIn('Screenshots/2021/2021-05-02 090000 IMG_2000.PNG.jpg', now)
        self.assertIn('unknown-date/received.jpg', now)
        self.assertIn('notes.txt', now)  # not a photo: left alone
        self.assertEqual(sum(1 for k in now if k.startswith('Duplicates/')), 1)
        # every file is byte-for-byte the same
        self.assertEqual(sorted(sha(v) for v in now.values()), sorted(self.before.values()))
        # the file date is the capture date
        got = dt.datetime.fromtimestamp(os.stat(now['2019/2019-03-01 120000 IMG_1000.JPG']).st_mtime)
        self.assertEqual(got, dt.datetime(2019, 3, 1, 12))
        # the run's copy is kept in a hidden folder
        self.assertTrue(os.path.isdir(os.path.join(self.photos, '.voto-sort')))

        self.run_tool('undo', run)
        self.assertEqual({n: sha(os.path.join(self.photos, n)) for n in self.listing()}, self.before)
        for n, m in self.mtimes.items():
            self.assertAlmostEqual(os.stat(os.path.join(self.photos, n)).st_mtime, m, delta=2.1)  # FAT: 2s steps

    def test_month_and_names(self):
        self.run_tool('scan', self.photos, '--no-health')
        run = self.the_run()
        self.run_tool('plan', run, '--by', 'month', '--names', 'compact', '--videos')
        self.run_tool('apply', run, '--allow-battery')
        now = self.files_now()
        self.assertIn('2019/03 March/20190301_120000_IMG_1000.JPG', now)
        self.assertIn('Videos/2020/07 July/20200704_183000_IMG_3000.MOV', now)
        self.run_tool('undo', run)
        self.assertEqual(set(self.listing()), set(self.before))


class Recovery(Dump, unittest.TestCase):
    """What happens when things go wrong between sorting and undo."""

    def test_undo_keeps_folders_that_were_there(self):
        own = os.path.join(self.photos, '2019')
        os.makedirs(os.path.join(own, '.edits'))
        write(os.path.join(own, '.edits', 'my-notes.txt'), 'mine')
        write(os.path.join(own, '.album-order'), 'mine')
        run = self.sorted_run()
        self.assertTrue(os.path.isdir(os.path.join(self.photos, '2020')))
        self.run_tool('undo', run)
        self.assertTrue(os.path.isfile(os.path.join(own, '.edits', 'my-notes.txt')))
        self.assertTrue(os.path.isfile(os.path.join(own, '.album-order')))
        self.assertFalse(os.path.exists(os.path.join(self.photos, '2020')))  # made by the run: removed
        self.assertEqual({n: sha(os.path.join(self.photos, n)) for n in self.listing() if n != '2019'},
                         self.before)

    def test_undo_without_folder_record_keeps_hidden_user_files(self):
        """Runs from before 2.1 did not record which folders they made."""
        own = os.path.join(self.photos, '2019')
        os.makedirs(os.path.join(own, '.edits'))
        write(os.path.join(own, '.edits', 'my-notes.txt'), 'mine')
        run = self.sorted_run()
        self.edit_meta(run, made_dirs=None)
        self.run_tool('undo', run)
        self.assertTrue(os.path.isfile(os.path.join(own, '.edits', 'my-notes.txt')))
        self.assertFalse(os.path.exists(os.path.join(self.photos, '2020')))

    def test_undo_goes_on_past_a_missing_file(self):
        run = self.sorted_run()
        gone = self.files_now()['2019/2019-03-01 120000 IMG_1000.JPG']
        os.rename(gone, gone + '.renamed')
        out = self.run_tool('undo', run, code=1)
        self.assertIn('could not be put back', out)
        self.assertEqual(set(self.listing()) | {'IMG_1000.JPG'}, set(self.before) | {'2019'})
        self.assertTrue(os.path.isfile(gone + '.renamed'))  # left exactly as it was
        self.run_tool('undo', run, code=1)  # again: same answer, no crash, nothing else changes
        os.rename(gone + '.renamed', gone)  # put it back where the sort put it: now undo finishes
        self.run_tool('undo', run)
        self.assertEqual({n: sha(os.path.join(self.photos, n)) for n in self.listing()}, self.before)

    def test_moves_lost_by_an_unplug_are_found_again(self):
        """The log says DONE, but the rename never reached the drive: the file is at its old name."""
        run = self.sorted_run()
        lost = [r for r in self.plan_rows(run) if '/' in r['dst']][-3:]
        for r in lost:
            os.rename(os.path.join(self.photos, r['dst']), os.path.join(self.photos, r['src']))
        self.run_tool('dates', run)  # no crash on the missing files
        out = self.run_tool('apply', run, '--allow-battery')
        self.assertIn('3 moved', out)
        self.run_tool('verify', run, '--no-health')
        for r in lost:  # undo after another lost undo: the files are found at their new place again
            os.rename(os.path.join(self.photos, r['dst']), os.path.join(self.photos, r['src']))
        self.run_tool('undo', run)
        self.assertEqual({n: sha(os.path.join(self.photos, n)) for n in self.listing()}, self.before)

    def test_a_resumed_sort_goes_on_past_a_changed_file(self):
        """Stopped after part of it; then one unsorted photo is deleted. The rest still gets sorted."""
        self.run_tool('scan', self.photos, '--no-health')
        run = self.the_run()
        self.run_tool('plan', run, '--by', 'year')
        self.run_tool('apply', run, '--allow-battery', '--only', '2019')
        rest = [r for r in self.plan_rows(run) if not r['dst'].startswith('2019/')]
        os.remove(os.path.join(self.photos, rest[0]['src']))
        out = self.run_tool('apply', run, '--allow-battery')
        self.assertIn('left out', out)
        self.assertIn('All moved', out)
        self.assertIn('not checked', self.run_tool('verify', run, '--no-health'))
        self.run_tool('undo', run)
        self.assertEqual(set(self.listing()), set(self.before) - {rest[0]['src']})

    def test_dates_and_check_do_not_outlive_more_moves(self):
        self.run_tool('scan', self.photos, '--no-health')
        run = self.the_run()
        self.run_tool('plan', run, '--by', 'year')
        self.run_tool('apply', run, '--allow-battery', '--only', '2019')
        self.run_tool('dates', run)
        self.run_tool('verify', run, '--no-health')
        self.run_tool('apply', run, '--allow-battery')
        meta = self.edit_meta(run)
        self.assertNotIn('dates_done', meta)
        self.assertNotIn('verified', meta)

    def test_apply_explains_instead_of_crashing(self):
        self.run_tool('scan', self.photos, '--no-health')
        run = self.the_run()
        self.run_tool('plan', run, '--by', 'year')
        self.assertIn('no folder called 2091', self.run_tool('apply', run, '--allow-battery', '--only', '2091', code=1))
        write(os.path.join(self.photos, '2020'), 'a file where a folder has to go')
        out = self.run_tool('apply', run, '--allow-battery', code=1)
        self.assertIn('there is a file called 2020', out)
        self.assertNotIn('Traceback', out)
        os.remove(os.path.join(self.photos, '2020'))
        if os.name != 'nt' and os.geteuid() != 0 and not os.environ.get('VOTO_TEST_DIR'):
            # a locked card: the folder cannot be written to (FAT ignores chmod: tested by hand there)
            os.chmod(self.photos, 0o555)
            try:
                out = self.run_tool('apply', run, '--allow-battery', code=1)
            finally:
                os.chmod(self.photos, 0o755)
            self.assertIn('cannot be written to', out)
        self.assertEqual({n: sha(os.path.join(self.photos, n)) for n in self.listing()}, self.before)

    def test_a_move_cut_off_at_the_very_end_is_not_forgotten(self):
        """Undo stopped while putting back its last file: undo again must still finish the job."""
        run = self.sorted_run()
        rows = self.plan_rows(run)
        with open(os.path.join(run, 'journal.log'), 'a', encoding='utf-8') as j:
            for r in rows:
                os.rename(os.path.join(self.photos, r['dst']), os.path.join(self.photos, r['src']))
                j.write(f'UNDO-START {r["id"]}\n' + ('' if r is rows[-1] else f'UNDO-DONE {r["id"]}\n'))
        out = self.run_tool('undo', run)
        self.assertNotIn('Nothing to undo', out)
        self.assertEqual({n: sha(os.path.join(self.photos, n)) for n in self.listing()}, self.before)
        self.assertEqual(sorted(n for n in os.listdir(self.photos) if not n.startswith('._')),
                         sorted(self.listing()))  # no folders, no .voto-sort left

    def test_a_different_drive_at_the_same_place_is_refused(self):
        """Camera cards often share their name and folders. Undo must not run on the wrong one."""
        run = self.sorted_run()
        os.rename(os.path.join(self.photos, '.voto-sort'), os.path.join(self.photos, '.other'))
        self.edit_meta(run, drive_id='NOT-THIS-DRIVE')
        before = self.files_now()
        out = self.run_tool('undo', run, code=1)
        self.assertIn('not the one this run was made on', out)
        self.assertEqual(self.files_now(), before)

    def test_a_file_cut_off_mid_move_does_not_block_the_rest(self):
        """Unplugged in the middle of one rename: the drive may keep neither name, or both."""
        import shutil
        run = self.sorted_run()
        rows = [r for r in self.plan_rows(run) if '/' in r['dst']]
        lost, double = rows[0], rows[1]
        away = os.path.join(self.tmp.name, 'away')
        shutil.move(os.path.join(self.photos, lost['dst']), away)               # under neither name
        shutil.copy2(os.path.join(self.photos, double['dst']), os.path.join(self.photos, double['src']))
        with open(os.path.join(run, 'journal.log'), 'a') as j:
            j.write(f'UNDO-START {lost["id"]}\nUNDO-START {double["id"]}\n')
        out = self.run_tool('undo', run, code=1)
        self.assertIn('under neither name', out)
        self.assertIn('both the old and the new name', out)
        back = set(self.listing())
        for r in rows[2:]:
            self.assertIn(r['src'], back)  # everything else went back
        self.assertTrue(os.path.isfile(os.path.join(self.photos, double['dst'])))  # both left as they are
        shutil.move(away, os.path.join(self.photos, lost['dst']))  # found again (e.g. by a drive check)
        os.remove(os.path.join(self.photos, double['src']))
        self.run_tool('undo', run)
        self.assertEqual({n: sha(os.path.join(self.photos, n)) for n in self.listing()}, self.before)

    def test_verify_says_when_files_are_not_sorted_yet(self):
        run = self.sorted_run()
        r = [r for r in self.plan_rows(run) if '/' in r['dst']][-1]
        os.rename(os.path.join(self.photos, r['dst']), os.path.join(self.photos, r['src']))
        out = self.run_tool('verify', run, '--no-health')
        self.assertIn('not sorted yet', out)
        self.assertIn('reached the drive', out)

    def test_own_disk_runs_keep_no_drive_id(self):
        """The Mac's own disk reports a new id after every macOS update: it must not be used."""
        if os.environ.get('VOTO_TEST_DIR'):
            self.skipTest('photos are on a test drive')
        self.run_tool('scan', self.photos, '--no-health')
        with open(os.path.join(self.the_run(), 'run.json'), encoding='utf-8') as f:
            self.assertEqual(json.load(f)['drive_id'], '')

    def test_skipping_the_final_check_is_not_unfinished(self):
        import voto_sort as v
        plan = [{}] * 10
        self.assertTrue(v.unfinished({}, plan, 4))                       # stopped partway
        self.assertTrue(v.unfinished({}, plan, 10))                      # dates never set
        self.assertFalse(v.unfinished({'dates_done': 1}, plan, 10))      # done, check skipped
        self.assertFalse(v.unfinished({}, plan, 0))                      # nothing moved
        self.assertFalse(v.unfinished({'undone': 1}, plan, 4))           # an undo left files: not a sort
        self.assertTrue(v.undo_unfinished({'undone': 1}, 4))
        self.assertFalse(v.undo_unfinished({'undone': 1, 'undo_kept': 1}, 4))
        self.assertFalse(v.undo_unfinished({'undone': 1}, 0))
        self.assertFalse(v.undo_unfinished({}, 4))

    def test_an_undo_that_left_files_is_not_a_sort_to_continue(self):
        run = self.sorted_run()
        gone = self.files_now()['2019/2019-03-01 120000 IMG_1000.JPG']
        os.rename(gone, gone + '.renamed')
        self.run_tool('undo', run, code=1)
        meta = self.edit_meta(run)
        self.assertTrue(meta.get('undone'))
        self.assertIn('undone', self.run_tool('runs'))
        os.rename(gone + '.renamed', gone)
        self.run_tool('apply', run, '--allow-battery')  # sorting again on purpose clears it
        meta = self.edit_meta(run)
        self.assertNotIn('undone', meta)

    def test_fat32_limit_counts_files_already_there(self):
        import voto_sort as v
        self.run_tool('scan', self.photos, '--no-health')
        run = self.the_run()
        self.edit_meta(run, fstype='msdos')
        old = v.FAT_DIR_LIMIT
        try:
            v.FAT_DIR_LIMIT = 125  # room for about 100 entries
            plan, info = v.build_plan(run, by='year')
            self.assertEqual(info['too_full'], [])
            os.makedirs(os.path.join(self.photos, '2019'))
            for i in range(80):
                write(os.path.join(self.photos, '2019', f'earlier photo {i:03d}.jpg'), 'x')
            plan, info = v.build_plan(run, by='year')
            self.assertEqual(info['too_full'], ['2019'])
        finally:
            v.FAT_DIR_LIMIT = old

    @unittest.skipUnless(sys.platform.startswith('linux'), 'only Linux allows names that are not valid UTF-8')
    def test_names_that_are_not_text(self):
        name = os.fsencode(self.photos) + b'/IMG_\xff\xfe.JPG'
        jpeg(name, dt.datetime(2022, 2, 2, 2), salt=b'odd')
        before = sorted(os.listdir(os.fsencode(self.photos)))
        run = self.sorted_run()
        self.assertIn(b'2022-02-02 020000 IMG_\xff\xfe.JPG', os.listdir(os.fsencode(self.photos) + b'/2022'))
        self.run_tool('undo', run)
        self.assertEqual(sorted(n for n in os.listdir(os.fsencode(self.photos)) if not n.startswith(b'.')),
                         [n for n in before if not n.startswith(b'.')])


class Merge(unittest.TestCase):
    """voto-sort -m: several folders, each with subfolders, into one sorted folder."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, 'home')
        os.makedirs(self.home)
        self.drive = tempfile.TemporaryDirectory(dir=os.environ.get('VOTO_TEST_DIR') or None)
        self.media = os.path.join(self.drive.name, 'Media')
        a, b, c = (os.path.join(self.media, n) for n in ('iphone5', 'iphone11', 'latest'))
        for d in (a, b, c):
            os.makedirs(d)
        t = dt.datetime(2019, 3, 1, 12)
        # iphone5: sorted the old way, loose dated files + subfolders + an earlier run's notes
        jpeg(os.path.join(a, '2019-03-01 120000 IMG_1.JPG'), t, salt=b'1')
        os.makedirs(os.path.join(a, 'Screenshots'))
        jpeg(os.path.join(a, 'Screenshots', '2020-01-01 090000 IMG_2.PNG.jpg'), dt.datetime(2020, 1, 1, 9),
             model='', comment='Screenshot', salt=b'2')
        os.makedirs(os.path.join(a, 'unknown-date'))
        jpeg(os.path.join(a, 'unknown-date', 'received.jpg'), None, model='', salt=b'3')
        os.makedirs(os.path.join(a, '.voto-sort', 'iphone5-old'))
        write(os.path.join(a, '.voto-sort', 'iphone5-old', 'plan.csv'), 'id,src,dst\n')
        write(os.path.join(a, '.DS_Store'), 'junk')
        # iphone11: year folders, a copy of iphone5's photo, the same name with other content, a note
        os.makedirs(os.path.join(b, '2019'))
        jpeg(os.path.join(b, '2019', '2019-03-01 120000 IMG_1.JPG'), t, salt=b'1')       # exact copy
        os.makedirs(os.path.join(b, '2021'))
        jpeg(os.path.join(b, '2021', '2021-06-01 100000 IMG_7.JPG'), dt.datetime(2021, 6, 1, 10), salt=b'7')
        write(os.path.join(b, 'notes.txt'), 'not a photo: stays')
        # latest: an earlier Duplicates folder and a same-named, different photo
        os.makedirs(os.path.join(c, '2021'))
        jpeg(os.path.join(c, '2021', '2021-06-01 100000 IMG_7.JPG'), dt.datetime(2021, 6, 1, 10), salt=b'other')
        os.makedirs(os.path.join(c, 'Duplicates'))
        jpeg(os.path.join(c, 'Duplicates', 'IMG_7 2.JPG'), dt.datetime(2021, 6, 1, 10), salt=b'7')  # copy
        mov(os.path.join(c, 'IMG_9.MOV'), dt.datetime(2022, 2, 2, 22))
        self.sources = [a, b, c]
        self.before = self.files_now()
        self.env = dict(os.environ, HOME=self.home, USERPROFILE=self.home, NO_COLOR='1',
                        PYTHONIOENCODING='utf-8')

    def tearDown(self):
        self.drive.cleanup()
        self.tmp.cleanup()

    run_tool = Dump.run_tool
    plan_rows = Dump.plan_rows

    def the_run(self):
        """The newest run (by when it was made: names like Media-… and merge-… sort apart)."""
        runs = os.path.join(self.home, 'voto-sort-runs')
        made = lambda r: json.load(open(os.path.join(runs, r, 'run.json'), encoding='utf-8'))['created']
        return os.path.join(runs, max(os.listdir(runs), key=made))

    def files_now(self):
        """{path inside Media: fingerprint} of every visible file."""
        out = {}
        for root, dirs, files in os.walk(self.media):
            dirs[:] = [d for d in dirs if not d.startswith('.')]
            for n in files:
                if not n.startswith('.'):
                    p = os.path.join(root, n)
                    out[os.path.relpath(p, self.media).replace(os.sep, '/')] = sha(p)
        return out

    def merged(self, *extra):
        self.run_tool('scan', *self.sources, '--no-health', *extra)
        run = self.the_run()
        self.run_tool('plan', run, '--by', 'year', '--screenshots', '--duplicates')
        out = self.run_tool('apply', run, '--allow-battery')
        return run, out

    def test_merge_sort_check_undo(self):
        run, out = self.merged()
        now = self.files_now()
        self.assertIn('Photos/2019/2019-03-01 120000 IMG_1.JPG', now)
        self.assertIn('Photos/Screenshots/2020/2020-01-01 090000 IMG_2.PNG.jpg', now)
        self.assertIn('Photos/unknown-date/received.jpg', now)
        self.assertIn('Photos/2022/2022-02-02 220000 IMG_9.MOV', now)
        # the same name with other content: both kept, one with (2)
        self.assertIn('Photos/2021/2021-06-01 100000 IMG_7.JPG', now)
        self.assertIn('Photos/2021/2021-06-01 100000 IMG_7 (2).JPG', now)
        # exact copies across the phones: one stays, the others are set aside, nothing deleted
        dupes = [k for k in now if k.startswith('Photos/Duplicates/')]
        self.assertEqual(len(dupes), 2, now)
        self.assertNotIn('Photos/Duplicates/IMG_7 2.JPG', [k for k in now if '/2021/' in k])
        self.assertEqual(sorted(now.values()), sorted(self.before.values()))
        # emptied folders are gone (an earlier run's notes with them); one with a note stays
        self.assertFalse(os.path.exists(self.sources[0]))
        self.assertFalse(os.path.exists(self.sources[2]))
        self.assertEqual([n for n in os.listdir(self.sources[1]) if not n.startswith('.')], ['notes.txt'])
        self.assertIn('iphone11 stays', out)
        self.assertTrue(os.path.isdir(os.path.join(self.media, '.voto-sort')))
        self.run_tool('dates', run)
        self.assertIn('Everything checks out', self.run_tool('verify', run, '--no-health'))

        self.run_tool('undo', run)
        self.assertEqual(self.files_now(), self.before)
        self.assertFalse(os.path.exists(os.path.join(self.media, 'Photos')))
        self.assertFalse(os.path.exists(os.path.join(self.media, '.voto-sort')))

    def test_into_one_of_them(self):
        run, out = self.merged('--into', self.sources[1])
        now = self.files_now()
        self.assertIn('iphone11/2019/2019-03-01 120000 IMG_1.JPG', now)  # was there: stays
        self.assertIn('iphone11/2022/2022-02-02 220000 IMG_9.MOV', now)
        self.assertIn('iphone11/notes.txt', now)
        moved = {r['src'] for r in self.plan_rows(run)}
        self.assertNotIn('iphone11/2019/2019-03-01 120000 IMG_1.JPG', moved)
        self.assertNotIn('iphone11/2021/2021-06-01 100000 IMG_7.JPG', moved)
        self.assertFalse(os.path.exists(self.sources[0]))
        self.assertEqual(sorted(now.values()), sorted(self.before.values()))
        self.run_tool('undo', run)
        self.assertEqual(self.files_now(), self.before)

    def test_a_test_batch_inside_the_merge_folder(self):
        self.run_tool('scan', *self.sources, '--no-health')
        run = self.the_run()
        out = self.run_tool('plan', run, '--by', 'year')
        self.assertIn('Photos/', out)
        self.run_tool('apply', run, '--allow-battery', '--only', '2022')
        now = self.files_now()
        self.assertIn('Photos/2022/2022-02-02 220000 IMG_9.MOV', now)
        self.assertEqual(sum(1 for k in now if k.startswith('Photos/')), 1)
        self.assertTrue(os.path.isdir(self.sources[0]))  # not finished: nothing is removed yet
        self.run_tool('undo', run)
        self.assertEqual(self.files_now(), self.before)

    def test_earlier_runs_wait_for_the_merge_to_be_undone(self):
        a = self.sources[0]
        jpeg(os.path.join(a, 'IMG_5.JPG'), dt.datetime(2018, 5, 5, 5), salt=b'5')
        self.run_tool('scan', a, '--no-health')
        first = self.the_run()
        self.run_tool('plan', first, '--by', 'year')
        self.run_tool('apply', first, '--allow-battery')
        before = self.files_now()
        run, out = self.merged()
        self.assertIn('merged later', self.run_tool('runs'))
        self.assertIn('Undo that merge first', self.run_tool('undo', first, code=1))
        self.run_tool('undo', run)
        self.assertEqual(self.files_now(), before)
        self.run_tool('undo', first)  # now it can
        self.assertIn('iphone5/IMG_5.JPG', self.files_now())

    def test_runs_from_before_drive_ids_are_marked_too(self):
        self.run_tool('scan', self.sources[2], '--no-health')
        first = self.the_run()
        self.run_tool('plan', first, '--by', 'year')
        self.run_tool('apply', first, '--allow-battery')
        Dump.edit_meta(self, first, drive_id=None, tool='voto-sort 2.0')  # 2.0 kept no drive id
        run, out = self.merged()
        self.assertIn('Undo that merge first', self.run_tool('undo', first, code=1))

    def test_a_merge_is_unfinished_until_its_folders_are_tidied(self):
        import voto_sort as v
        meta = {'merge': {'sources': ['a'], 'into': 'Photos'}, 'dates_done': 1}
        self.assertTrue(v.unfinished(meta, [1, 2], 2))
        meta['tidied'] = []
        self.assertFalse(v.unfinished(meta, [1, 2], 2))
        self.assertFalse(v.unfinished({'dates_done': 1}, [1, 2], 2))  # not a merge: nothing to tidy

    def test_libraries_and_recycle_bins_are_left_alone(self):
        b = self.sources[1]
        lib = os.path.join(b, 'Photos Library.photoslibrary', 'originals')
        os.makedirs(os.path.join(lib, '0'))
        os.makedirs(os.path.join(lib, '1'))  # empty, and must stay so
        jpeg(os.path.join(lib, '0', 'ABCD.jpeg'), dt.datetime(2019, 1, 1), salt=b'lib')
        os.makedirs(os.path.join(b, '$RECYCLE.BIN'))
        jpeg(os.path.join(b, '$RECYCLE.BIN', 'deleted.jpg'), dt.datetime(2019, 1, 2), salt=b'bin')
        self.before = self.files_now()
        run, out = self.merged()
        self.assertTrue(os.path.isfile(os.path.join(lib, '0', 'ABCD.jpeg')))
        self.assertTrue(os.path.isdir(os.path.join(lib, '1')))
        self.assertTrue(os.path.isfile(os.path.join(b, '$RECYCLE.BIN', 'deleted.jpg')))
        self.assertFalse(any('ABCD' in r['src'] or 'deleted' in r['src'] for r in self.plan_rows(run)))
        self.run_tool('undo', run)
        self.assertEqual(self.files_now(), self.before)

    def test_folders_empty_before_stay_and_undo_brings_everything_back(self):
        a, b, c = self.sources
        os.makedirs(os.path.join(a, 'To print'))
        os.makedirs(os.path.join(c, 'Trip', 'keep'))
        dirs = lambda: sorted(os.path.relpath(d, self.media) for d, _, _ in os.walk(self.media))
        before_dirs = dirs()
        run, out = self.merged()
        self.assertTrue(os.path.isdir(os.path.join(a, 'To print')))  # not emptied by the merge: stays
        self.assertTrue(os.path.isdir(os.path.join(c, 'Trip', 'keep')))
        self.assertFalse(os.path.exists(os.path.join(a, 'Screenshots')))  # emptied by it: gone
        self.assertIn('iphone5 stays', out)
        self.assertIn('To print/', out)
        self.run_tool('undo', run)
        self.assertEqual(self.files_now(), self.before)
        self.assertEqual(dirs(), before_dirs)  # every folder, the earlier run's .voto-sort notes too
        self.assertTrue(os.path.isfile(os.path.join(a, '.voto-sort', 'iphone5-old', 'plan.csv')))

    def test_undo_goes_on_when_a_folder_cannot_come_back(self):
        run, out = self.merged()
        a = self.sources[0]
        self.assertFalse(os.path.exists(a))
        write(a, 'a file where the folder was')
        out = self.run_tool('undo', run, code=1)
        self.assertIn('cannot be made again', out)
        now = self.files_now()
        self.assertIn('iphone11/2021/2021-06-01 100000 IMG_7.JPG', now)  # the others are back
        self.assertIn('latest/IMG_9.MOV', now)

    def test_a_merge_that_moved_nothing_does_not_block_earlier_runs(self):
        self.run_tool('scan', self.sources[2], '--no-health')
        first = self.the_run()
        self.run_tool('plan', first, '--by', 'year')
        self.run_tool('apply', first, '--allow-battery')
        self.run_tool('scan', *self.sources, '--no-health')
        run = self.the_run()
        self.run_tool('plan', run, '--by', 'year')
        Dump.edit_meta(self, first, merged_into=os.path.basename(run))  # stopped right after marking
        self.assertIn('Nothing to undo', self.run_tool('undo', run))
        self.run_tool('undo', first)

    def test_earlier_merges_and_sorts_around_a_folder_are_marked(self):
        a, b, c = self.sources
        self.run_tool('scan', a, '--into', a, '--no-health')  # an earlier merge into iphone5 itself
        m1 = self.the_run()
        self.run_tool('plan', m1, '--by', 'year')
        self.run_tool('apply', m1, '--allow-battery')
        jpeg(os.path.join(self.media, 'loose.jpg'), dt.datetime(2017, 7, 7), salt=b'loose')
        self.before['loose.jpg'] = sha(os.path.join(self.media, 'loose.jpg'))
        self.run_tool('scan', self.media, '--no-health')  # a sort of Media makes Media/2017
        around = self.the_run()
        self.run_tool('plan', around, '--by', 'year')
        self.run_tool('apply', around, '--allow-battery')
        self.run_tool('scan', a, os.path.join(self.media, '2017'), '--into', a, '--no-health')
        m2 = self.the_run()
        self.run_tool('plan', m2, '--by', 'year')
        self.run_tool('apply', m2, '--allow-battery')
        self.assertIn('Undo that merge first', self.run_tool('undo', m1, code=1))
        self.assertIn('Undo that merge first', self.run_tool('undo', around, code=1))
        self.run_tool('undo', m2)
        self.run_tool('undo', around)
        self.run_tool('undo', m1)
        self.assertEqual(self.files_now(), self.before)

    def test_into_one_of_them_keeps_the_copy_already_there(self):
        a, b, c = self.sources
        jpeg(os.path.join(c, 'IMG_1.JPG'), dt.datetime(2019, 3, 1, 12), salt=b'1')  # copy, other name
        self.run_tool('scan', b, c, '--into', b, '--no-health')
        run = self.the_run()
        self.run_tool('plan', run, '--by', 'year', '--duplicates')
        moved = {r['src']: r['dst'] for r in self.plan_rows(run)}
        self.assertNotIn('iphone11/2019/2019-03-01 120000 IMG_1.JPG', moved)  # stays where it is
        self.assertTrue(moved['latest/IMG_1.JPG'].startswith('iphone11/Duplicates/'))

    def test_into_a_source_spelled_another_way(self):
        other = os.path.join(self.media, 'IPHONE11')
        if not os.path.isdir(other):
            self.skipTest('this file system tells upper and lower case apart')
        import voto_sort as v
        setup = v.merge_setup(self.sources, other)
        self.assertEqual(setup['into'], 'iphone11')

    def test_the_guided_merge_continues_a_stopped_one(self):
        import voto_sort as v
        from unittest import mock
        target = os.path.join(self.media, 'All')
        runs = os.path.join(self.home, 'voto-sort-runs')
        for stop in ('partway', 'before dates'):
            with self.subTest(stop=stop):
                self.run_tool('scan', *self.sources, '--into', target, '--no-health')
                run = self.the_run()
                self.run_tool('plan', run, '--by', 'year')
                self.run_tool('apply', run, '--allow-battery', *(['--only', '2021'] if stop == 'partway' else []))
                with mock.patch.multiple(v, RUNS_HOME=runs, OLD_RUNS_HOME=runs + '-old', CACHE_HOME=self.home,
                                         on_battery=lambda: False, keep_awake=lambda: None,
                                         choose=mock.Mock(return_value=0), confirm=mock.Mock(return_value=False),
                                         say=lambda *a, **k: None), mock.patch.object(v.T, 'interactive', True):
                    v.wizard_merge(self.sources, target)
                meta = json.load(open(os.path.join(run, 'run.json'), encoding='utf-8'))
                self.assertTrue(meta.get('dates_done'))
                self.assertIn('tidied', meta)
                self.assertFalse(os.path.exists(self.sources[0]))
                self.run_tool('undo', run)
                self.assertEqual(self.files_now(), self.before)

    def test_folders_are_copied_never_moved(self):
        """macOS does not update a FAT folder's link to its parent when the folder is moved, and the
        drive check then reports it. Only files are moved; voto-sort's notes folders are copied."""
        import voto_sort as v
        from unittest import mock
        real = v.move_no_overwrite

        def files_only(a, b):
            self.assertFalse(os.path.isdir(a), f'a folder was moved: {a}')
            return real(a, b)
        self.run_tool('scan', *self.sources, '--no-health')
        run = self.the_run()
        self.run_tool('plan', run, '--by', 'year')
        runs = os.path.join(self.home, 'voto-sort-runs')
        dirs = lambda: sorted(os.path.relpath(d, self.media) for d, _, _ in os.walk(self.media)
                              if os.sep + '.voto-sort' + os.sep + 'merge-' not in d + os.sep
                              and not d.endswith(os.sep + '.voto-sort'))
        before = dirs()
        with mock.patch.multiple(v, RUNS_HOME=runs, OLD_RUNS_HOME=runs + '-old', move_no_overwrite=files_only,
                                 keep_awake=lambda: None, say=lambda *a, **k: None):
            v.apply_moves(run)
            removed, kept = v.tidy_merge(run)
            self.assertIn('iphone5', removed)
            self.assertFalse(os.path.exists(self.sources[0]))
            v.undo(run)
        self.assertEqual(self.files_now(), self.before)
        self.assertEqual(dirs(), before)
        self.assertTrue(os.path.isfile(os.path.join(self.sources[0], '.voto-sort', 'iphone5-old', 'plan.csv')))

    def test_undo_after_the_folder_was_renamed_changes_nothing(self):
        run, out = self.merged()
        photos, renamed = os.path.join(self.media, 'Photos'), os.path.join(self.media, 'iphones')
        os.rename(photos, renamed)
        after = self.files_now()
        out = self.run_tool('undo', run, code=1)
        self.assertIn('Was that folder renamed or moved?', out)
        self.assertIn('Photos', out)
        self.assertEqual(self.files_now(), after)
        self.assertFalse(os.path.exists(self.sources[0]))  # no empty folders brought back
        self.assertNotIn('undone', json.load(open(os.path.join(run, 'run.json'), encoding='utf-8')))
        os.rename(renamed, photos)  # its old name back: undo works
        self.run_tool('undo', run)
        self.assertEqual(self.files_now(), self.before)

    def test_refuses_what_cannot_be_merged(self):
        a, b, c = self.sources
        out = self.run_tool('scan', a, os.path.join(a, 'Screenshots'), '--no-health', code=1)
        self.assertIn('Name only the outer one', out)
        out = self.run_tool('scan', a, b, '--into', os.path.join(a, 'new'), '--no-health', code=1)
        self.assertIn('which is being merged', out)
        out = self.run_tool('scan', a, b, '--into', c, '--no-health', code=1)  # has files, not named
        self.assertIn('already has files', out)
        self.assertFalse(os.path.exists(os.path.join(self.home, 'voto-sort-runs')))
        self.assertEqual(self.files_now(), self.before)

    def test_the_guided_merge_needs_a_terminal(self):
        self.assertIn('needs a Terminal', self.run_tool('-m', *self.sources, code=1))

    def test_default_target_and_dragged_paths(self):
        import voto_sort as v
        a, b, c = self.sources
        self.assertEqual(v.default_target([a, b]), os.path.join(self.media, 'Photos'))
        os.makedirs(os.path.join(self.media, 'Photos'))
        write(os.path.join(self.media, 'Photos', 'x.txt'), 'taken')
        self.assertEqual(v.default_target([a, b]), os.path.join(self.media, 'Photos 2'))
        self.assertEqual(v.default_target([a]), a)  # one folder: sorted into itself
        if os.name != 'nt':
            self.assertEqual(v.split_dragged(r'/Volumes/MY\ SD/iphone5 /Volumes/MY\ SD/latest '),
                             ['/Volumes/MY SD/iphone5', '/Volumes/MY SD/latest'])
            self.assertEqual(v.split_dragged("'/a b/c' /d"), ['/a b/c', '/d'])


class Libraries(unittest.TestCase):
    def test_refuses_photo_libraries(self):
        with tempfile.TemporaryDirectory() as d:
            inside = os.path.join(d, 'Photos Library.photoslibrary', 'originals', 'A')
            os.makedirs(inside)
            jpeg(os.path.join(inside, 'IMG_1.JPG'), dt.datetime(2020, 1, 1))
            env = dict(os.environ, HOME=d, USERPROFILE=d, NO_COLOR='1', PYTHONIOENCODING='utf-8')
            r = subprocess.run([sys.executable, TOOL, 'scan', inside, '--no-health'], env=env,
                               capture_output=True, text=True, encoding='utf-8', stdin=subprocess.DEVNULL)
            self.assertEqual(r.returncode, 1)
            self.assertIn('Photos library', r.stdout + r.stderr)
            self.assertFalse(os.path.exists(os.path.join(d, 'voto-sort-runs')))  # nothing was started
            self.assertEqual(os.listdir(inside), ['IMG_1.JPG'])


class Pieces(unittest.TestCase):
    def test_mounted_fat_marks_are_not_problems(self):
        import voto_sort as v
        out = ['fsck.fat 4.2 (2021-01-31)', 'There are differences between boot sector and its backup.',
               'This is mostly harmless. Differences: (offset:original/backup)', '  65:01/00',
               '  Not automatically fixing this.',
               'Dirty bit is set. Fs was not properly unmounted and some data may be corrupt.',
               ' Automatically removing dirty bit.', 'Leaving filesystem unchanged.',
               '/dev/loop0: 3 files, 25/129022 clusters']
        self.assertEqual(v.fsck_issues(out), [])
        broken = out[:4] + ['  71:4e/41'] + out[4:] + ['/DCIM/IMG_1.JPG', '  Has a large number of bad entries.']
        self.assertIn('71:4e/41', v.fsck_issues(broken))
        self.assertIn('/DCIM/IMG_1.JPG', v.fsck_issues(broken))

    def test_never_overwrites(self):
        import voto_sort as v
        with tempfile.TemporaryDirectory() as d:
            a, b = os.path.join(d, 'a'), os.path.join(d, 'b')
            write(a, 'a')
            write(b, 'b')
            with self.assertRaises(OSError):
                v.move_no_overwrite(a, b)
            with open(b) as f:
                self.assertEqual(f.read(), 'b')
            v.move_no_overwrite(a, os.path.join(d, 'c'))
            self.assertFalse(os.path.exists(a))

    def test_builtin_exif_reader(self):
        import voto_sort as v
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'x.jpg')
            jpeg(p, dt.datetime(2023, 7, 2, 10, 5, 9), (38.7223, -9.1393), comment='Screenshot')
            date, src, model, gps, shot = v.builtin_photo_meta(p)
            self.assertEqual(date, dt.datetime(2023, 7, 2, 10, 5, 9))
            self.assertEqual(src, 'exif:DateTimeOriginal')
            self.assertEqual(model, 'iPhone 11')
            self.assertAlmostEqual(gps[0], 38.7223, places=3)
            self.assertAlmostEqual(gps[1], -9.1393, places=3)
            self.assertTrue(shot)

    def test_set_times(self):
        import voto_sort as v
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'x')
            write(p, 'x')
            ts = dt.datetime(2018, 4, 10, 14).timestamp()
            v.set_times(p, ts, ts)
            self.assertAlmostEqual(os.stat(p).st_mtime, ts, places=0)
            created = v.created_time(os.stat(p))
            if created != '':  # Linux keeps no settable creation date
                self.assertAlmostEqual(created, ts, places=0)

    def test_another_card_is_not_this_run(self):
        import voto_sort as v
        meta = {'folder': '/Volumes/NO NAME/DCIM', 'mountpoint': '/Volumes/NO NAME', 'drive_id': 'CARD-A'}
        with unittest.mock.patch.object(v, 'drive_id', lambda m: 'CARD-B'):
            self.assertFalse(v.same_place(meta, '/Volumes/NO NAME/DCIM', '/Volumes/NO NAME', [], 'R'))
        with unittest.mock.patch.object(v, 'drive_id', lambda m: 'CARD-A'):
            self.assertTrue(v.same_place(meta, '/Volumes/NO NAME 1/DCIM', '/Volumes/NO NAME 1', [], 'R'))
        with unittest.mock.patch.object(v, 'drive_id', lambda m: ''):  # the system does not say
            with unittest.mock.patch.object(v, 'has_side_copy', lambda f, r: False):
                self.assertFalse(v.same_place(meta, '/Volumes/NO NAME/DCIM', '/Volumes/NO NAME', [], 'R'))
            with unittest.mock.patch.object(v, 'has_side_copy', lambda f, r: True):
                self.assertTrue(v.same_place(meta, '/Volumes/NO NAME/DCIM', '/Volumes/NO NAME', [], 'R'))
        old = dict(meta, drive_id='')  # own disk, or a run from before 2.1: the path decides
        self.assertTrue(v.same_place(old, '/Volumes/NO NAME/DCIM', '/Volumes/NO NAME', [], 'R'))

    def test_fat_entries_for_names_that_are_not_text(self):
        import voto_sort as v
        self.assertEqual(v.fat_entries('IMG_\udcff\udcfe.JPG'), v.fat_entries('IMG_ab.JPG'))

    def test_fsck_reports_real_cluster_problems(self):
        import voto_sort as v
        self.assertIn('Reclaimed 2 unused clusters (8192 bytes) in 1 chain.',
                      v.fsck_issues(['fsck.fat 4.2', 'Reclaimed 2 unused clusters (8192 bytes) in 1 chain.',
                                     '/dev/sdb1: 3 files, 25/129022 clusters']))

    def test_only_junk(self):
        import voto_sort as v
        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, '.DS_Store'), '')
            write(os.path.join(d, '._IMG_1.JPG'), '')
            self.assertTrue(v.only_junk(d))
            write(os.path.join(d, '.picasa.ini'), 'a person or an app put this here')
            self.assertFalse(v.only_junk(d))
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, '.edits'))
            self.assertFalse(v.only_junk(d))

    def test_damaged_json_is_not_a_crash(self):
        import voto_sort as v
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'places.json')
            write(p, '{"50.06,19.94": {"pla')  # cut off halfway
            self.assertEqual(v.load_json(p, {}), {})
            v.save_json(p, {'a': 1})
            self.assertEqual(v.load_json(p, {}), {'a': 1})
            self.assertEqual(os.listdir(d), ['places.json'])

    def test_names_that_are_not_text_survive_our_files(self):
        import voto_sort as v
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'scan.csv')
            odd = 'IMG_\udcff.JPG' if os.name != 'nt' else 'IMG_\ud800.JPG'
            v.write_csv(p, ['name'], [{'name': odd}])
            self.assertEqual(v.read_csv(p), [{'name': odd}])

    def test_date_fields_are_tried_in_turn(self):
        """A blank 'taken' date must not fall through to the 'modified' date, with or without Pillow."""
        import voto_sort as v
        exif = b'Exif\0\0' + _tiff('Camera', sub_dates=[(36867, '0000:00:00 00:00:00'),
                                                       (36868, '2019:05:05 10:00:00')],
                                   ifd0_dates=[(306, '2024:06:01 12:00:00')])
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'x.jpg')
            if v.Image is not None:  # a real picture, so Pillow itself reads it
                v.Image.new('RGB', (8, 8)).save(p, 'JPEG', exif=exif)
                with v.Image.open(p) as im:
                    self.assertEqual(im.getexif().get(306), '2024:06:01 12:00:00')
            else:
                jpeg(p, None, sub_dates=[(36867, '0000:00:00 00:00:00'), (36868, '2019:05:05 10:00:00')],
                     ifd0_dates=[(306, '2024:06:01 12:00:00')])
            for pillow in (v.Image, None):
                with unittest.mock.patch.object(v, 'Image', pillow):
                    date, src = v.photo_meta(p)[:2]
                    self.assertEqual((date, src), (dt.datetime(2019, 5, 5, 10), 'exif:DateTimeDigitized'))

    def test_action_camera_video_clock(self):
        import voto_sort as v

        def atom(t, b):
            return struct.pack('>I4s', 8 + len(b), t) + b
        secs = int((dt.datetime(2022, 8, 1, 9, 30) - v.QT_EPOCH).total_seconds())
        mvhd = atom(b'mvhd', bytes(4) + struct.pack('>I', secs) + bytes(92))
        with tempfile.TemporaryDirectory() as d:
            for maker, want in ((b'GoPro', dt.datetime(2022, 8, 1, 9, 30)),
                                (b'Pixel', dt.datetime.fromtimestamp(
                                    dt.datetime(2022, 8, 1, 9, 30, tzinfo=dt.timezone.utc).timestamp()))):
                p = os.path.join(d, 'v.mp4')
                with open(p, 'wb') as f:
                    f.write(atom(b'ftyp', b'mp42' + bytes(4)) + atom(b'moov', mvhd + atom(b'udta', maker)))
                self.assertEqual(v.video_meta(p)[0], want, maker)

    def test_test_batch_needs_a_small_folder(self):
        import voto_sort as v
        flat = [{'dst': f'2020-01-0{i} IMG_{i}.JPG'} for i in range(1, 6)]
        self.assertIsNone(v.test_batch_folder(flat))  # Just rename: nothing to try first
        one = [{'dst': f'2020/IMG_{i}.JPG'} for i in range(6)]
        self.assertIsNone(v.test_batch_folder(one))   # one folder would be everything
        two = one + [{'dst': f'2021/IMG_{i}.JPG'} for i in range(9)]
        self.assertEqual(v.test_batch_folder(two), '2020')

    def test_files_gone_during_scan(self):
        import voto_sort as v
        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, 'a.jpg'), 'abc')
            self.assertEqual(v.file_sizes(d, ['a.jpg', 'gone.jpg']), {'a.jpg': 3})

    def test_inside_the_drive(self):
        import voto_sort as v
        self.assertTrue(v._inside('/Volumes/CARD/DCIM', '/Volumes/CARD'))
        self.assertFalse(v._inside('/Volumes/CARD 2', '/Volumes/CARD'))
        self.assertFalse(v._inside('', '/Volumes/CARD'))

    def test_finds_a_drive_mounted_somewhere_else(self):
        """A drive that comes back as 'NO NAME 1' or as F: instead of E: is followed;
        a different drive with the same folders is not."""
        import voto_sort as v
        from unittest import mock
        with tempfile.TemporaryDirectory() as root:
            a, b = os.path.join(root, 'A'), os.path.join(root, 'B')
            for m in (a, b):
                os.makedirs(os.path.join(m, 'DCIM'))
            ids = {a: 'OTHER-CARD', b: 'MY-CARD'}
            vol = lambda p: (a if p.startswith(a) else b if p.startswith(b) else '/', '', 'msdos')
            meta = {'folder': os.path.join(root, 'GONE', 'DCIM'), 'mountpoint': os.path.join(root, 'GONE'),
                    'drive_id': 'MY-CARD'}
            with mock.patch.object(v, 'mountpoints', lambda: [a, b]), \
                    mock.patch.object(v, 'volume_of', vol), mock.patch.object(v, 'drive_id', ids.get):
                self.assertEqual(v.find_folder('/runs/R1', meta), os.path.join(b, 'DCIM'))
                self.assertEqual(v.find_folder('/runs/R1', dict(meta, drive_id='NOT-HERE')), '')
                legacy = dict(meta, drive_id='')  # runs from before 2.1: the run's own copy decides
                self.assertEqual(v.find_folder('/runs/R1', legacy), '')
                os.makedirs(os.path.join(a, 'DCIM', '.voto-sort', 'R1'))
                self.assertEqual(v.find_folder('/runs/R1', legacy), os.path.join(a, 'DCIM'))

    def test_a_file_changed_mid_move_does_not_block_the_run(self):
        """Cut off mid-move, and the one name there has another size (edited): settle it, don't stop."""
        import voto_sort as v
        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, 'IMG_1.JPG'), 'edited after the scan')
            j = os.path.join(d, 'journal.log')
            write(j, 'START 1\n')
            plan = [{'id': '1', 'src': 'IMG_1.JPG', 'dst': '2020/IMG_1.JPG', 'size': '5'}]
            self.assertEqual(v.reconcile(d, plan, j), {'1': 'home'})   # the rename never happened
            os.makedirs(os.path.join(d, '2020'))
            os.rename(os.path.join(d, 'IMG_1.JPG'), os.path.join(d, '2020', 'IMG_1.JPG'))
            write(j, 'START 1\n')
            self.assertEqual(v.reconcile(d, plan, j), {'1': 'moved'})  # it was moved, then edited

    def test_volume_of(self):
        import voto_sort as v
        mnt, dev, fs = v.volume_of(HERE)
        self.assertTrue(mnt)
        self.assertTrue(v.is_internal(mnt) in (True, False))
        self.assertTrue(v.drive_total(mnt) > 0)


if __name__ == '__main__':
    unittest.main()
