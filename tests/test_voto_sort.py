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
