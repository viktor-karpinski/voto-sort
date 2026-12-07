"""End-to-end test: build a fake phone dump, sort it, check it, undo it.

Runs on macOS, Linux and Windows with only the Python standard library:
    python -m unittest discover -s tests -v
"""
import datetime as dt
import hashlib
import os
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, '..', 'voto_sort.py')
sys.path.insert(0, os.path.join(HERE, '..'))


# ---------------------------------------------------------------- fake files

def _tiff(model, when=None, gps=None, comment=None):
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
    ifd0_entries = [(272,) + ascii_(model)] if model else []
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


def jpeg(path, when=None, gps=None, model='iPhone 11', comment=None, salt=b''):
    exif = b'Exif\0\0' + _tiff(model, when, gps, comment)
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

class EndToEnd(unittest.TestCase):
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

    def run_tool(self, *args):
        r = subprocess.run([sys.executable, TOOL] + list(args), env=self.env, capture_output=True,
                           text=True, encoding='utf-8', errors='replace', stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, f'{args} failed:\n{r.stdout}\n{r.stderr}')
        return r.stdout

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

    def test_volume_of(self):
        import voto_sort as v
        mnt, dev, fs = v.volume_of(HERE)
        self.assertTrue(mnt)
        self.assertTrue(v.is_internal(mnt) in (True, False))
        self.assertTrue(v.drive_total(mnt) > 0)


if __name__ == '__main__':
    unittest.main()
