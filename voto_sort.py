#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""
voto-sort - put phone photos and videos back in the order you took them. Safely.

The guided way (recommended):
    voto-sort "/Volumes/MY DRIVE/Photos"
    voto-sort                      then drag a folder into the window

Step by step (for scripts):
    voto-sort scan   FOLDER [--no-health]   read-only: health check, dates, fingerprints
    voto-sort plan   RUN [--by year|month|event|location|flat] [--names dated|compact|keep]
                         [--screenshots] [--videos] [--duplicates] [--places]
    voto-sort apply  RUN [--only FOLDER]    move files as planned (journaled, resumable)
    voto-sort dates  RUN                    set Modified/Created to the capture date
    voto-sort verify RUN                    re-fingerprint every file + health check
    voto-sort undo   [RUN]                  put everything back exactly as it was
    voto-sort status RUN
    voto-sort runs                          list past runs

Only names, folders and file dates change. The photo/video data itself is never rewritten.
"""

import argparse
import atexit
import calendar
import collections
import csv
import ctypes
import datetime as dt
import hashlib
import json
import math
import os
import queue
import re
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

try:
    import termios
    import tty
except ImportError:  # not macOS/Linux
    termios = tty = None

try:
    from PIL import Image
except ImportError:  # falls back to macOS's sips for dates
    Image = None

VERSION = '2.0'
RUNS_HOME = os.path.expanduser('~/voto-sort-runs')
OLD_RUNS_HOME = os.path.expanduser('~/photo-sort-runs')   # runs made by photo-sort 1.x
CACHE_HOME = os.path.expanduser('~/.voto-sort')
PHOTO_EXT = {'.jpg', '.jpeg', '.png', '.gif', '.heic', '.heif', '.tif', '.tiff', '.webp', '.dng'}
VIDEO_EXT = {'.mov', '.mp4', '.m4v', '.3gp'}
SIDE = '.voto-sort'                 # hidden folder kept inside each sorted folder
OLD_SIDES = ('_voto-sort', '_photo-sort')  # where earlier versions kept it
UNKNOWN = 'unknown-date'
DUPES = 'Duplicates'
SHOTS = 'Screenshots'
VIDS = 'Videos'
NO_PLACE = 'No location'
DATE_PREFIX = re.compile(r'^(\d{4}-\d\d-\d\d (\d{6}|\d\d\.\d\d\.\d\d) |\d{8}_\d{6}_)')
SCREENSHOT_NAME = re.compile(r'screenshot|screen shot|zrzut ekranu|bildschirmfoto|captura de pantalla|'
                             r'capture d.?[ée]cran|schermata|skjermbilde|snímek obrazovky', re.I)
MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
          'September', 'October', 'November', 'December']
EVENT_GAP_HOURS = 12      # a new event starts after this long without photos
EVENT_MIN_FILES = 8       # smaller bursts stay loose in the year folder
BATCH = 500
FAT_DIR_LIMIT = 65536     # FAT32: max 32-byte entries in one folder
FAT_SAFE_SHARE = 0.80
PLAN_FIELDS = ['id', 'src', 'dst', 'size', 'sha256', 'date', 'source', 'orig_mtime', 'orig_crtime']
SCAN_FIELDS = ['name', 'size', 'sha256', 'date', 'source', 'kind', 'model', 'lat', 'lon',
               'orig_mtime', 'orig_crtime', 'error']


class Problem(Exception):
    """Something the person needs to know about; nothing more was changed."""


class Quit(Exception):
    """The person chose to stop."""


# =================================================================== terminal UI

class _Term:
    pass


T = _Term()


def _term_setup():
    T.tty_out = sys.stdout.isatty()
    T.interactive = T.tty_out and sys.stdin.isatty() and termios is not None
    T.color = (T.tty_out or os.environ.get('FORCE_COLOR')) and 'NO_COLOR' not in os.environ \
        and os.environ.get('TERM', '') != 'dumb'
    T.true = os.environ.get('COLORTERM', '').lower() in ('truecolor', '24bit') or \
        os.environ.get('TERM_PROGRAM', '') in ('iTerm.app', 'WezTerm', 'vscode', 'ghostty', 'WarpTerminal')


_term_setup()

# Palette from vorder.io: greens on dark ink, amber and red for warnings.
MINT, LEAF, FOREST = (125, 201, 143), (76, 192, 124), (41, 133, 77)   # green-200/300/500
BRAND = [MINT, LEAF]                               # logo only
ACCENT = LEAF                                      # ? ❯ ◉ and spinners
GREEN, CYAN = LEAF, MINT                           # ticks, answers
AMBER, YELLOW, RED = (224, 168, 60), (224, 168, 60), (224, 82, 79)
WHITE, GREY, DARK, TRACK = (237, 237, 234), (160, 160, 156), (117, 117, 112), (48, 52, 50)
SPIN = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
_ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')


def _to256(r, g, b):
    if max(r, g, b) - min(r, g, b) < 14:
        v = (r + g + b) // 3
        return 16 if v < 8 else 231 if v > 238 else 232 + round((v - 8) / 247 * 23)
    q = lambda v: 0 if v < 48 else (1 if v < 115 else (v - 35) // 40)
    return 16 + 36 * q(r) + 6 * q(g) + q(b)


def fg(c):
    if not T.color:
        return ''
    r, g, b = c
    return f'\x1b[38;2;{r};{g};{b}m' if T.true else f'\x1b[38;5;{_to256(r, g, b)}m'


def reset():
    return '\x1b[0m' if T.color else ''


def st(text, c=None, bold=False, dim=False):
    if not T.color:
        return str(text)
    pre = ('\x1b[1m' if bold else '') + ('\x1b[2m' if dim else '') + (fg(c) if c else '')
    return f'{pre}{text}\x1b[0m'


def grad(stops, t):
    t = min(max(t, 0.0), 1.0)
    n = len(stops) - 1
    i = min(int(t * n), n - 1)
    f = t * n - i
    a, b = stops[i], stops[i + 1]
    return tuple(int(a[k] + (b[k] - a[k]) * f) for k in range(3))


def gtext(s, stops=BRAND, bold=True, offset=0.0, span=None):
    """Text with a colour gradient across it."""
    if not T.color:
        return s
    n = span or max(len(s) - 1, 1)
    out = ['\x1b[1m' if bold else '']
    for i, ch in enumerate(s):
        out.append(ch if ch == ' ' else fg(grad(stops, offset + i / n)) + ch)
    return ''.join(out) + '\x1b[0m'


def width():
    return max(40, shutil.get_terminal_size((88, 24)).columns)


def vlen(s):
    return len(_ANSI.sub('', s))


def clip(s, w):
    if vlen(s) <= w:
        return s
    out, n, i = [], 0, 0
    while i < len(s) and n < w - 1:
        m = _ANSI.match(s, i)
        if m:
            out.append(m.group())
            i = m.end()
            continue
        out.append(s[i])
        n += 1
        i += 1
    return ''.join(out) + reset() + '…'


def cursor(show):
    if T.tty_out:
        sys.stdout.write('\x1b[?25h' if show else '\x1b[?25l')
        sys.stdout.flush()


atexit.register(lambda: cursor(True))


def say(s=''):
    print(s, flush=True)


def ok(msg):
    say(f'  {st("✔", GREEN, bold=True)} {msg}')


def warn(msg):
    say(f'  {st("▲", YELLOW, bold=True)} {msg}')


def bad(msg):
    say(f'  {st("✖", RED, bold=True)} {msg}')


def note(msg):
    say(f'    {st(msg, GREY)}')


def section(title):
    say()
    w = min(width() - 4, 64)
    say(f'  {st("◆ " + title, ACCENT, bold=True)}')
    say(f'  {st("─" * w, TRACK)}')


def human(n):
    n = float(n)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{int(n)} B' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024


def fmt_dur(s):
    s = int(max(s, 0))
    if s < 60:
        return f'{s}s'
    if s < 3600:
        return f'{s // 60}m {s % 60:02d}s'
    return f'{s // 3600}h {s % 3600 // 60:02d}m'


def plural(n, word, many=None):
    return f'{n:,} {word if n == 1 else (many or word + "s")}'


LOGO = [
    '██╗   ██╗ ██████╗ ████████╗ ██████╗ ',
    '██║   ██║██╔═══██╗╚══██╔══╝██╔═══██╗',
    '██║   ██║██║   ██║   ██║   ██║   ██║',
    '╚██╗ ██╔╝██║   ██║   ██║   ██║   ██║',
    ' ╚████╔╝ ╚██████╔╝   ██║   ╚██████╔╝',
    '  ╚═══╝   ╚═════╝    ╚═╝    ╚═════╝ ',
]


def banner():
    say()
    if width() >= 46:
        span = len(LOGO[0]) + 10
        for row, line in enumerate(LOGO):
            say('  ' + gtext(line, offset=row * 0.04, span=span))
        say()
        say('  ' + st('sort', MINT, bold=True) +
            st(f'  your photos, back in the order you took them  ·  v{VERSION}', GREY))
    else:
        say('  ' + st('VOTO-SORT', ACCENT, bold=True) + st(f'  v{VERSION}', GREY))


class Live:
    """A block of lines redrawn in place (menus, progress bars)."""

    def __init__(self):
        self.n = 0

    def draw(self, lines):
        w = width() - 1
        buf = f'\x1b[{self.n}F' if self.n else ''
        for line in lines:
            buf += '\x1b[2K' + clip(line, w) + '\n'
        extra = self.n - len(lines)
        if extra > 0:
            buf += '\x1b[2K\n' * extra + f'\x1b[{extra}F'
        sys.stdout.write(buf)
        sys.stdout.flush()
        self.n = len(lines)


KEYS = {b'\x1b[A': 'up', b'\x1bOA': 'up', b'\x1b[B': 'down', b'\x1bOB': 'down',
        b'\x1b[C': 'right', b'\x1bOC': 'right', b'\x1b[D': 'left', b'\x1bOD': 'left',
        b'\r': 'enter', b'\n': 'enter', b' ': 'space', b'\t': 'down', b'\x1b': 'esc'}


def read_key():
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        b = os.read(fd, 1)
        if b == b'\x1b':
            while len(b) < 3 and select.select([fd], [], [], 0.03)[0]:
                b += os.read(fd, 1)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    if b in (b'\x03', b'\x04'):
        raise KeyboardInterrupt
    return KEYS.get(b, b.decode('utf8', 'ignore').lower())


def _answered(question, answer):
    return f'  {st("✔", GREEN, bold=True)} {st(question, WHITE)} {st("·", DARK)} {st(answer, CYAN, bold=True)}'


def choose(question, options, default=0, hint='↑↓ move · enter pick'):
    """options: list of dicts {label, desc, off (reason it can't be picked)}. Returns the index."""
    enabled = [i for i, o in enumerate(options) if not o.get('off')]
    if not enabled:
        raise Problem('no option is possible here')
    i = default if default in enabled else enabled[0]
    if not T.interactive:
        say(f'  ? {question}')
        for k, o in enumerate(options):
            say(f'    {k + 1}. {o["label"]}' + (f'  ({o["off"]})' if o.get('off') else f'  {o.get("desc", "")}'))
        while True:
            a = input(f'  choose 1-{len(options)} [{i + 1}]: ').strip()
            if not a:
                return i
            if a.isdigit() and int(a) - 1 in enabled:
                return int(a) - 1
    live = Live()
    cursor(False)
    try:
        while True:
            lines = [f'  {st("?", ACCENT, bold=True)} {st(question, WHITE, bold=True)}   {st(hint, DARK)}']
            for k, o in enumerate(options):
                off = o.get('off')
                if k == i:
                    head = f'   {st("❯", ACCENT, bold=True)} {st(o["label"], ACCENT, bold=True)}'
                else:
                    head = f'     {st(o["label"], DARK if off else WHITE)}'
                desc = off or o.get('desc', '')
                lines.append(head + (f'   {st(desc, DARK if off else GREY)}' if desc else ''))
            live.draw(lines)
            k = read_key()
            if k in ('up', 'k', 'left'):
                i = enabled[(enabled.index(i) - 1) % len(enabled)]
            elif k in ('down', 'j', 'right'):
                i = enabled[(enabled.index(i) + 1) % len(enabled)]
            elif k.isdigit() and int(k) - 1 in enabled:
                i = int(k) - 1
            elif k == 'enter':
                break
            elif k in ('q', 'esc'):
                raise Quit
        live.draw([_answered(question, options[i]['label'])])
    finally:
        cursor(True)
    return i


def confirm(question, default=True, extra=''):
    if not T.interactive:
        a = input(f'  ? {question} {extra} [{"Y/n" if default else "y/N"}]: ').strip().lower()
        return default if not a else a.startswith('y')
    val = default
    live = Live()
    cursor(False)
    try:
        while True:
            yes = st('❯ Yes', ACCENT, bold=True) if val else st('  Yes', GREY)
            no = st('❯ No', RED, bold=True) if not val else st('  No', GREY)
            live.draw([f'  {st("?", ACCENT, bold=True)} {st(question, WHITE, bold=True)}'
                       + (f' {st(extra, GREY)}' if extra else '')
                       + f'   {yes}   {no}   {st("←→ switch · y / n · enter", DARK)}'])
            k = read_key()
            if k in ('left', 'right', 'up', 'down', 'space'):
                val = not val
            elif k == 'y':
                val = True
                break
            elif k == 'n':
                val = False
                break
            elif k == 'enter':
                break
            elif k in ('q', 'esc'):
                raise Quit
        live.draw([_answered(question, 'Yes' if val else 'No')])
    finally:
        cursor(True)
    return val


def pick_many(question, options, hint='↑↓ move · space tick · enter done'):
    """options: list of dicts {label, desc, on, off}. Returns the list of ticked indexes."""
    on = [bool(o.get('on')) and not o.get('off') for o in options]
    if not T.interactive:
        res = []
        for k, o in enumerate(options):
            if not o.get('off') and confirm(o['label'], default=on[k], extra=o.get('desc', '')):
                res.append(k)
        return res
    i = 0
    live = Live()
    cursor(False)
    try:
        while True:
            lines = [f'  {st("?", ACCENT, bold=True)} {st(question, WHITE, bold=True)}   {st(hint, DARK)}']
            for k, o in enumerate(options):
                off = o.get('off')
                box = st('◉', ACCENT, bold=True) if on[k] else st('○', DARK if off else GREY)
                ptr = st('❯', ACCENT, bold=True) if k == i else ' '
                lab = st(o['label'], ACCENT, bold=True) if k == i and not off else st(o['label'], DARK if off else WHITE)
                desc = off or o.get('desc', '')
                lines.append(f'   {ptr} {box} {lab}' + (f'   {st(desc, DARK if off else GREY)}' if desc else ''))
            live.draw(lines)
            k = read_key()
            if k in ('up', 'k'):
                i = (i - 1) % len(options)
            elif k in ('down', 'j'):
                i = (i + 1) % len(options)
            elif k in ('space', 'x', 'right', 'left') and not options[i].get('off'):
                on[i] = not on[i]
            elif k == 'enter':
                break
            elif k in ('q', 'esc'):
                raise Quit
        picked = [options[k]['label'] for k in range(len(options)) if on[k]]
        live.draw([_answered(question, ', '.join(picked) if picked else 'nothing extra')])
    finally:
        cursor(True)
    return [k for k in range(len(options)) if on[k]]


class Bar:
    """A gradient progress bar with speed and time left."""

    def __init__(self, label, total, unit='files'):
        self.label, self.total, self.unit = label, max(total, 1), unit
        self.done, self.name, self.spin, self.last = 0, '', 0, 0.0
        self.t0 = time.time()
        self.live = Live() if T.tty_out else None
        self.next_pct = 10
        cursor(False)

    def update(self, done, name=''):
        self.done, self.name = done, name
        now = time.time()
        if self.live:
            if now - self.last >= 0.08:
                self.last = now
                self.spin += 1
                self.live.draw([self._line()])
        elif done * 100 / self.total >= self.next_pct:
            say(f'  {self.label}: {self.next_pct}%')
            self.next_pct += 10

    def finish(self, summary=''):
        self.done = self.total
        line = self._line(final=True, summary=summary)
        if self.live:
            self.live.draw([line])
        else:
            say(_ANSI.sub('', line))
        cursor(True)

    def _bar(self, frac, w):
        cells = frac * w
        full = int(cells)
        half = cells - full >= 0.5
        if not T.color:
            return '[' + '#' * full + ('>' if half else '') + '-' * (w - full - (1 if half else 0)) + ']'
        out = []
        for k in range(w):
            c = MINT
            if k < full:
                out.append(fg(c) + '━')
            elif k == full and half:
                out.append(fg(c) + '╸')
            else:
                out.append(fg(TRACK) + '━')
        return ''.join(out) + reset()

    def _line(self, final=False, summary=''):
        w = width() - 1
        frac = min(self.done / self.total, 1.0)
        el = time.time() - self.t0
        icon = st('✔', GREEN, bold=True) if final else st(SPIN[self.spin % len(SPIN)], ACCENT, bold=True)
        label = st(self.label.ljust(18), WHITE, bold=True)
        pct = st(f'{frac * 100:3.0f}%', WHITE, bold=True)
        if self.unit == 'bytes':
            bits = [f'{human(self.done)} of {human(self.total)}']
        else:
            bits = [f'{self.done:,}/{self.total:,}']
        if final:
            bits = [summary] if summary else bits
            if el >= 2:
                bits.append(f'in {fmt_dur(el)}')
        elif el > 1.5 and self.done:
            rate = self.done / el
            bits.append(f'{human(rate)}/s' if self.unit == 'bytes' else f'{rate:,.0f}/s')
            bits.append(f'{fmt_dur((self.total - self.done) / rate)} left')
        tail = st('  ·  '.join(bits), GREY)
        fixed = 2 + 2 + 18 + 2 + 2 + 4 + 2 + vlen(tail)
        bw = max(10, min(34, w - fixed))
        line = f'  {icon} {label}  {self._bar(frac, bw)}  {pct}  {tail}'
        if self.name and not final:
            room = w - vlen(line) - 3
            if room > 10:
                nm = self.name if len(self.name) <= room else '…' + self.name[-(room - 1):]
                line += '   ' + st(nm, DARK)
        return line


class Spinner:
    def __init__(self, label):
        self.label, self.t0, self.k = label, time.time(), 0
        self.live = Live() if T.tty_out else None
        self.status = ''
        self.hint = ''
        self.est = 0  # expected seconds: when set, a bar fills over that time
        cursor(False)
        if not self.live:
            say(f'  {label} ...')

    def tick(self, status=None):
        if status is not None:
            self.status = status
        self.k += 1
        if self.live and self.est:
            s = st(SPIN[self.k % len(SPIN)], ACCENT, bold=True)
            el = time.time() - self.t0
            frac = min(el / self.est, 0.99)
            left = self.est - el
            tail = f'about {fmt_dur(left)} left' if left >= 2 else 'almost done'
            self.live.draw([f'  {s} {st(self.label.ljust(18), WHITE, bold=True)}  {Bar._bar(None, frac, 34)}  '
                            f'{st(f"{frac * 100:3.0f}%", WHITE, bold=True)}  {st(tail, GREY)}'
                            + (f'  {st("·", DARK)}  {st(self.hint, DARK)}' if self.hint else '')])
        elif self.live:
            s = st(SPIN[self.k % len(SPIN)], ACCENT, bold=True)
            self.live.draw([f'  {s} {st(self.label, WHITE, bold=True)}'
                            + (f'  {st("·", DARK)}  {st(self.status, GREY)}' if self.status else '')
                            + f'  {st(fmt_dur(time.time() - self.t0), WHITE)}'
                            + (f'  {st(self.hint, DARK)}' if self.hint else '')])

    def finish(self, good, msg):
        icon = st('✔', GREEN, bold=True) if good else st('▲', YELLOW, bold=True)
        el = time.time() - self.t0
        line = f'  {icon} {msg}' + (f'  {st("in " + fmt_dur(el), DARK)}' if el >= 2 else '')
        if good is None:  # quiet: the line disappears
            if self.live:
                self.live.draw([])
            cursor(True)
            return
        if self.live:
            self.live.draw([line])
        else:
            say(_ANSI.sub('', line))
        cursor(True)


# ============================================================== system helpers

def keep_awake():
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
    """(mountpoint, device, fstype) of the volume holding path."""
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


def fs_name(fs):
    return {'msdos': 'FAT32', 'exfat': 'exFAT', 'apfs': 'APFS', 'hfs': 'Mac OS Extended',
            'ntfs': 'NTFS'}.get(fs, fs or 'unknown')


def is_internal(mnt):
    return mnt == '/' or mnt.startswith('/System/')


_libc = ctypes.CDLL('libc.dylib', use_errno=True) if sys.platform == 'darwin' else None
RENAME_EXCL = 0x00000004


def move_no_overwrite(src, dst):
    """Rename src -> dst; never overwrite. Same volume only, so no data is copied."""
    if _libc is not None:
        if _libc.renamex_np(os.fsencode(src), os.fsencode(dst), RENAME_EXCL) == 0:
            return
        err = ctypes.get_errno()
        if err not in (45, 78):  # anything but "not supported here"
            raise OSError(err, os.strerror(err), src)
    if os.path.lexists(dst):
        raise FileExistsError(f'target already exists: {dst}')
    os.rename(src, dst)


class _AttrList(ctypes.Structure):
    _fields_ = [('bitmapcount', ctypes.c_ushort), ('reserved', ctypes.c_uint16),
                ('commonattr', ctypes.c_uint32), ('volattr', ctypes.c_uint32),
                ('dirattr', ctypes.c_uint32), ('fileattr', ctypes.c_uint32),
                ('forkattr', ctypes.c_uint32)]


class _Timespec(ctypes.Structure):
    _fields_ = [('tv_sec', ctypes.c_long), ('tv_nsec', ctypes.c_long)]


def set_created(path, ts):
    """Set Finder's 'Date Created'."""
    if _libc is None:
        return
    al = _AttrList(5, 0, 0x00000200, 0, 0, 0, 0)  # ATTR_CMN_CRTIME
    t = _Timespec(int(ts), 0)
    if _libc.setattrlist(os.fsencode(path), ctypes.byref(al), ctypes.byref(t), ctypes.sizeof(t), 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), path)


def set_times(path, ts_m, ts_c):
    s = os.stat(path)
    os.utime(path, (s.st_atime, ts_m))
    if ts_c not in ('', None):
        set_created(path, float(ts_c))


def fsync_append(fh, line):
    fh.write(line + '\n')
    fh.flush()
    os.fsync(fh.fileno())


def open_journal(path):
    """Append to the log; if a crash left a half-written last line, end it first."""
    if os.path.exists(path) and os.path.getsize(path):
        with open(path, 'rb') as f:
            f.seek(-1, os.SEEK_END)
            torn = f.read(1) != b'\n'
        if torn:
            with open(path, 'a') as f:
                fsync_append(f, '')
    return open(path, 'a')


# =========================================================== drive health check

class Health:
    def __init__(self, status, issues=None, text='', holder=''):
        self.status, self.issues, self.text, self.holder = status, issues or [], text, holder


PHASES = [('Phase 1', 'reading the file table'), ('Phase 2', 'checking every folder'),
          ('Phase 3', 'looking for lost pieces'), ('Phase 4', 'checking the rest'),
          ('unmounted', 'drive is offline while macOS checks it'), ('Restoring', 'mounting the drive again')]


def _friendly_issue(line):
    m = re.search(r"`\.\.' entry in (.+?) has (?:non-zero|incorrect) start cluster", line)
    if m:
        return f'folder link inside {m.group(1)} points to the wrong place'
    return line.replace('Warning: ', '').strip()


CHECK_TIMES = os.path.join(CACHE_HOME, 'check-times.json')


def _check_key(mnt):
    """Identify a drive by name and size, to remember how long its check takes."""
    try:
        v = os.statvfs(mnt)
        size = v.f_blocks * v.f_frsize
    except OSError:
        size = 0
    return f'{os.path.basename(mnt)}|{size}', size


def _check_times():
    try:
        with open(CHECK_TIMES) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_check_time(key, secs):
    times = _check_times()
    times[key] = round(secs, 1)
    try:
        os.makedirs(CACHE_HOME, exist_ok=True)
        with open(CHECK_TIMES + '.tmp', 'w') as f:
            json.dump(times, f, indent=1)
        os.replace(CHECK_TIMES + '.tmp', CHECK_TIMES)
    except OSError:
        pass


def health_check(folder, repair=False, label=None):
    """Run macOS's disk check (or repair) with a live spinner."""
    mnt, dev, fs = volume_of(folder)
    if is_internal(mnt):
        return Health('internal')
    cmd = ['diskutil', 'repairVolume' if repair else 'verifyVolume', mnt]
    drive_key, size = _check_key(mnt)
    spin = Spinner(label or ('Repairing the drive' if repair else 'Checking drive'))
    # macOS gives no progress, so the bar fills over the time this drive took last time
    # (first time: a guess from its size, about 70s per TB on FAT32)
    spin.est = _check_times().get(drive_key) or max(5.0, size / 1e12 * 70)
    spin.hint = "don't unplug it"
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    q = queue.Queue()
    threading.Thread(target=lambda: [q.put(l) for l in proc.stdout] and None, daemon=True).start()
    lines = []
    while True:
        try:
            line = q.get(timeout=0.1)
            lines.append(line.rstrip('\n'))
            for key, words in PHASES:
                if key in line:
                    spin.tick(words)
                    break
            else:
                spin.tick()
        except queue.Empty:
            if proc.poll() is not None and q.empty():
                break
            spin.tick()
    text = '\n'.join(lines)
    # diskutil remounts by itself; wait for the folder to be back
    for _ in range(60):
        if os.path.isdir(folder):
            break
        time.sleep(0.5)
    issues, fixed = [], []
    for k, line in enumerate(lines):
        if line.startswith('Correct?') and k:
            (fixed if 'yes' in line else issues).append(_friendly_issue(lines[k - 1]))
    if 'Unable to unmount' in text or 'dissented' in text or 'could not be unmounted' in text:
        m = re.search(r'dissented by PID \d+ \(([^)]+)\)', text)
        holder = os.path.basename(m.group(1)) if m else ''
        spin.finish(False, 'Health check could not run: the drive is busy')
        return Health('busy', text=text, holder=holder)
    if repair:
        good = proc.returncode == 0
        spin.finish(good, f'Repaired {plural(len(fixed), "problem")}' if good else 'Repair did not finish')
        return Health('repaired' if good else 'failed', fixed, text)
    if not repair and (proc.returncode == 0 or issues):
        _save_check_time(drive_key, time.time() - spin.t0)
    if proc.returncode == 0 and not issues:
        spin.finish(True, 'Drive is healthy')
        return Health('ok', text=text)
    if issues:
        spin.finish(False, f'Found {plural(len(issues), "small problem")} on the drive')
        return Health('issues', issues, text)
    spin.finish(False, 'Health check reported an error')
    return Health('failed', text=text)


# ======================================================== reading what's in files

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


def _gps(ex):
    try:
        g = ex.get_ifd(0x8825)
        if not g or 2 not in g or 4 not in g:
            return None

        def dms(v):
            d, m, s = [float(x) for x in v]
            return d + m / 60 + s / 3600

        lat, lon = dms(g[2]), dms(g[4])
        ref = lambda v: v.decode() if isinstance(v, bytes) else str(v or '')
        if ref(g.get(1)).upper().startswith('S'):
            lat = -lat
        if ref(g.get(3)).upper().startswith('W'):
            lon = -lon
        if abs(lat) < 1e-6 and abs(lon) < 1e-6 or abs(lat) > 90 or abs(lon) > 180:
            return None
        return round(lat, 5), round(lon, 5)
    except Exception:
        return None


def photo_meta(p):
    """(date, source, model, gps, screenshot_hint)"""
    if Image is not None:
        try:
            with Image.open(p) as im:
                ex = im.getexif()
                sub = ex.get_ifd(0x8769)
                model = str(ex.get(272) or '').strip('\x00 ')
                gps = _gps(ex)
                comment = sub.get(0x9286, b'')
                comment = comment.decode('utf8', 'ignore') if isinstance(comment, bytes) else str(comment)
                xmp = im.info.get('XML:com.adobe.xmp') or im.info.get('xmp') or ''
                if isinstance(xmp, bytes):
                    xmp = xmp.decode('utf8', 'ignore')
                shot = 'Screenshot' in comment or 'Screenshot' in xmp
                d, src = None, 'none'
                for tag, name in ((36867, 'exif:DateTimeOriginal'), (36868, 'exif:DateTimeDigitized')):
                    if sub.get(tag):
                        d, src = parse_local(str(sub[tag])), name
                        break
                if d is None and ex.get(306):
                    d, src = parse_local(str(ex[306])), 'exif:DateTime'
                if d is None and xmp:
                    m = re.search(r'DateCreated[>="]+([0-9T:\-]+)', xmp)
                    if m:
                        d, src = parse_local(m.group(1)), 'xmp:DateCreated'
                return d, src, model, gps, shot
        except Exception:
            pass  # e.g. HEIC without a plugin: ask macOS
    try:
        out = subprocess.run(['sips', '-g', 'creation', p], capture_output=True, text=True, timeout=30).stdout
        m = re.search(r'creation:\s*(.+)', out)
        if m and parse_local(m.group(1)):
            return parse_local(m.group(1)), 'sips:creation', '', None, False
    except Exception:
        pass
    return None, 'none', '', None, False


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


def video_meta(p):
    """(date, source, model, gps)"""
    try:
        with open(p, 'rb') as f:
            end = os.path.getsize(p)
            moov = _find_atom(f, end, b'moov')
            if not moov:
                return None, 'none', '', None
            mstart, msize, mbody = moov
            f.seek(mbody)
            data = f.read(min(msize, 8_000_000))
            gps = None
            g = re.search(rb'([+-]\d{2}\.\d{3,})([+-]\d{3}\.\d{3,})', data)
            if g:
                lat, lon = float(g.group(1)), float(g.group(2))
                if abs(lat) <= 90 and abs(lon) <= 180 and (lat or lon):
                    gps = (round(lat, 5), round(lon, 5))
            m = re.search(rb'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)[+-]\d\d:?\d\d', data)
            if m:  # Apple creationdate: the phone's local time
                return parse_local(m.group(1).decode()), 'qt:creationdate', '', gps
            f.seek(mbody)
            mv = _find_atom(f, mstart + msize, b'mvhd')
            if mv:
                f.seek(mv[2])
                ver = f.read(4)[0]
                secs = struct.unpack('>Q' if ver == 1 else '>I', f.read(8 if ver == 1 else 4))[0]
                if secs:
                    utc = QT_EPOCH + dt.timedelta(seconds=secs)
                    return dt.datetime.fromtimestamp(calendar.timegm(utc.timetuple())), 'qt:mvhd(utc->local)', '', gps
            return None, 'none', '', gps
    except Exception:
        return None, 'none', '', None


def file_meta(p, name, ext):
    if ext in VIDEO_EXT:
        d, src, model, gps = video_meta(p)
        kind = 'video'
    else:
        d, src, model, gps, shot = photo_meta(p)
        kind = 'screenshot' if shot or SCREENSHOT_NAME.search(name) else 'photo'
    if d is not None and (d.year < 1995 or d > dt.datetime.now() + dt.timedelta(days=1)):
        d, src = None, src + '(implausible)'
    return d, src, kind, model, gps


# ================================================================== run folders

def run_paths(run):
    return {k: os.path.join(run, v) for k, v in
            (('meta', 'run.json'), ('scan', 'scan.csv'), ('plan', 'plan.csv'),
             ('journal', 'journal.log'), ('report', 'check-report.txt'))}


def load_meta(run):
    return json.load(open(run_paths(run)['meta']))


def save_meta(run, meta):
    p = run_paths(run)['meta']
    with open(p + '.tmp', 'w') as fh:
        json.dump(meta, fh, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(p + '.tmp', p)


def load_run(run):
    run = os.path.abspath(os.path.expanduser(run))
    p = run_paths(run)
    if not os.path.exists(p['meta']):
        raise Problem(f'{run} is not a voto-sort run folder.')
    plan = list(csv.DictReader(open(p['plan'], newline=''))) if os.path.exists(p['plan']) else []
    return run, p, load_meta(run), plan


def write_csv(path, fields, rows):
    with open(path + '.tmp', 'w', newline='') as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(path + '.tmp', path)


def journal_state(path):
    """Replay the log -> {id: 'moved' | 'start' | 'undo-start' | 'home'}."""
    state = {}
    if not os.path.exists(path):
        return state
    for line in open(path):
        parts = line.rstrip('\n').split(' ', 2)
        if len(parts) < 2:
            continue
        ev, i = parts[0], parts[1]
        state[i] = {'START': 'start', 'DONE': 'moved', 'UNDO-START': 'undo-start',
                    'UNDO-DONE': 'home'}.get(ev, state.get(i, 'home'))
    return state


def reconcile(folder, plan, jpath):
    """After an interruption, look at the disk to settle any half-recorded move."""
    state = journal_state(jpath)
    byid = {r['id']: r for r in plan}
    fixes = []
    for i, s in state.items():
        if s not in ('start', 'undo-start'):
            continue
        r = byid[i]
        src, dst = os.path.join(folder, r['src']), os.path.join(folder, r['dst'])
        se, de = os.path.lexists(src), os.path.lexists(dst)
        if de and not se:
            fixes.append(f'DONE {i} recovered')
        elif se and not de:
            fixes.append(f'UNDO-DONE {i} recovered')
        else:
            raise Problem(f'cannot tell where file #{i} is (original there: {se}, new place there: {de}):\n'
                          f'    {src}\n    {dst}\n  Nothing more was changed. Look at those two paths first.')
    if fixes:
        with open_journal(jpath) as fh:
            for line in fixes:
                fsync_append(fh, line)
    return journal_state(jpath)


def check_folder_ready(folder, meta):
    if not os.path.isdir(folder):
        raise Problem(f'{folder} is not there. Is the drive plugged in?')
    if volume_of(folder)[0] != meta['mountpoint']:
        raise Problem('the folder is no longer on the same drive as when it was scanned.')


def all_runs():
    out = []
    for home in (RUNS_HOME, OLD_RUNS_HOME):
        if not os.path.isdir(home):
            continue
        for n in sorted(os.listdir(home)):
            run = os.path.join(home, n)
            if os.path.exists(run_paths(run)['meta']):
                out.append(run)

    def created(run):
        try:
            return load_meta(run).get('created', 0)
        except Exception:
            return 0
    return sorted(out, key=created)  # oldest first, newest last


def run_progress(run):
    _, p, meta, plan = load_run(run)
    state = journal_state(p['journal'])
    moved = sum(1 for r in plan if state.get(r['id']) == 'moved')
    return meta, plan, moved


# ======================================================================== scan

def list_media(folder):
    media, other, subdirs = [], [], []
    for n in sorted(os.listdir(folder)):
        if n.startswith('.') or n in OLD_SIDES:
            continue
        p = os.path.join(folder, n)
        if os.path.isdir(p):
            subdirs.append(n)
        elif os.path.isfile(p) and not os.path.islink(p):
            (media if os.path.splitext(n)[1].lower() in PHOTO_EXT | VIDEO_EXT else other).append(n)
    return media, other, subdirs


def scan(folder, health=None):
    """Read every photo/video once: fingerprint + date + kind + camera + location. Read-only."""
    folder = os.path.abspath(folder)
    mnt, dev, fs = volume_of(folder)
    media, other, subdirs = list_media(folder)
    if not media:
        raise Problem('there are no photos or videos directly in this folder.')
    sizes = {n: os.path.getsize(os.path.join(folder, n)) for n in media}
    total = sum(sizes.values())
    bar = Bar('Reading files', total, unit='bytes')
    rows, done = [], 0
    for n in media:
        p = os.path.join(folder, n)
        ext = os.path.splitext(n)[1].lower()
        row = {'name': n, 'size': sizes[n], 'error': ''}
        try:
            s = os.stat(p)
            h = hashlib.sha256()
            with open(p, 'rb') as f:
                for chunk in iter(lambda: f.read(4 << 20), b''):
                    h.update(chunk)
                    done += len(chunk)
                    bar.update(done, n)
            d, src, kind, model, gps = file_meta(p, n, ext)
            row.update(sha256=h.hexdigest(), date=d.isoformat(sep=' ') if d else '', source=src,
                       kind=kind, model=model, lat=gps[0] if gps else '', lon=gps[1] if gps else '',
                       orig_mtime=s.st_mtime, orig_crtime=getattr(s, 'st_birthtime', ''))
        except OSError as e:
            row.update(error=f'{e.strerror or e}')
        rows.append(row)
        bar.update(done, n)
    bar.finish(f'{human(total)}, {plural(len(media), "file")}')

    os.makedirs(RUNS_HOME, exist_ok=True)
    stamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S')
    run = os.path.join(RUNS_HOME, f'{re.sub(r"[^A-Za-z0-9_-]+", "_", os.path.basename(folder))}-{stamp}')
    os.makedirs(run)
    p = run_paths(run)
    write_csv(p['scan'], SCAN_FIELDS, rows)
    meta = {'tool': f'voto-sort {VERSION}', 'folder': folder, 'mountpoint': mnt, 'fstype': fs,
            'device': dev, 'created': time.time(), 'health': health or 'skipped',
            'other_files': other, 'subfolders': subdirs}
    save_meta(run, meta)
    return run


def load_scan(run):
    rows = list(csv.DictReader(open(run_paths(run)['scan'], newline='')))
    for r in rows:
        r['dt'] = dt.datetime.fromisoformat(r['date']) if r.get('date') else None
        r['size'] = int(r['size'])
        r['gps'] = (float(r['lat']), float(r['lon'])) if r.get('lat') else None
    return rows


def summarize(rows):
    good = [r for r in rows if not r['error']]
    s = {'files': len(good), 'bytes': sum(r['size'] for r in good),
         'kinds': collections.Counter(r['kind'] for r in good),
         'years': collections.Counter(r['dt'].year for r in good if r['dt']),
         'undated': sum(1 for r in good if not r['dt']),
         'gps': sum(1 for r in good if r['gps']),
         'models': collections.Counter(r['model'] for r in good if r['model']),
         'unreadable': [r['name'] for r in rows if r['error']]}
    by_hash = collections.Counter(r['sha256'] for r in good)
    s['dupes'] = sum(c - 1 for c in by_hash.values() if c > 1)
    return s


def show_summary(s):
    section('What is inside')
    k = s['kinds']
    nfiles, nbytes = f'{s["files"]:,}', human(s['bytes'])
    say(f'    {st(nfiles, WHITE, bold=True)} {st("files", GREY)}  {st("·", DARK)}  '
        f'{st(nbytes, WHITE, bold=True)}  {st("·", DARK)}  '
        + st(f'{k["photo"]:,} photos  ·  {k["video"]:,} videos  ·  {k["screenshot"]:,} screenshots', GREY))
    say()
    years = sorted(s['years'])
    rows = [(str(y), s['years'][y]) for y in years]
    if s['undated']:
        rows.append(('no date', s['undated']))
    top = max([c for _, c in rows] or [1])
    bw = max(10, min(36, width() - 30))
    for idx, (label, c) in enumerate(rows):
        cells = c / top * bw
        full = int(cells)
        part = '▏▎▍▌▋▊▉'[min(int((cells - full) * 7), 6)] if cells - full > 0.07 else ''
        if not full and not part:
            part = '▏'
        color = MINT if label != 'no date' else DARK
        say(f'    {st(label.rjust(7), GREY)}  {st("█" * full + part, color)}{" " * (bw - full - len(part))}  '
            f'{st(f"{c:,}", WHITE)}')
    say()
    bits = [f'{st("●", CYAN)} {s["gps"]:,} with a location']
    if s['dupes']:
        bits.append(f'{st("●", AMBER)} {plural(s["dupes"], "exact duplicate")}')
    if s['models']:
        bits.append(f'{st("●", FOREST)} ' + ' · '.join(m for m, _ in s['models'].most_common(3)))
    say('    ' + '   '.join(bits))
    if s['unreadable']:
        warn(f'{plural(len(s["unreadable"]), "file")} could not be read. They stay where they are:')
        for n in s['unreadable'][:8]:
            note(n)


# ====================================================================== places

def _cell(gps):
    return f'{round(gps[0], 1):.1f},{round(gps[1], 1):.1f}'   # ~10 km area: groups nearby photos


def place_queries(rows):
    """{area: point to look up}: the average spot of the photos in each area, rounded to ~1 km."""
    acc = collections.defaultdict(list)
    for r in rows:
        if r['gps']:
            acc[_cell(r['gps'])].append(r['gps'])
    return {c: (round(sum(a for a, _ in v) / len(v), 2), round(sum(b for _, b in v) / len(v), 2))
            for c, v in acc.items()}


def lookup_places(queries):
    """Name each area via OpenStreetMap (1 request/second, cached). queries: {area: (lat, lon)}"""
    cells = list(queries)
    os.makedirs(CACHE_HOME, exist_ok=True)
    path = os.path.join(CACHE_HOME, 'places.json')
    cache = json.load(open(path)) if os.path.exists(path) else {}
    key = lambda c: '%.2f,%.2f' % queries[c]
    todo = [c for c in sorted(set(cells)) if key(c) not in cache]
    if todo:
        bar = Bar('Naming places', len(todo), unit='places')
        last, fails = 0.0, 0
        for i, c in enumerate(todo, 1):
            wait = 1.1 - (time.time() - last)
            if wait > 0:
                time.sleep(wait)
            last = time.time()
            lat, lon = queries[c]
            url = 'https://nominatim.openstreetmap.org/reverse?' + urllib.parse.urlencode(
                {'format': 'jsonv2', 'lat': lat, 'lon': lon, 'zoom': 10,
                 'accept-language': os.environ.get('VOTO_LANG', 'en')})
            req = urllib.request.Request(url, headers={'User-Agent': f'voto-sort/{VERSION} (photo organizer)'})
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    a = json.load(resp).get('address', {})
                cache[key(c)] = {'place': a.get('city') or a.get('town') or a.get('village') or a.get('municipality')
                            or a.get('county') or a.get('state') or '',
                            'country': a.get('country', ''), 'cc': a.get('country_code', '')}
            except Exception:
                fails += 1
                if fails >= 5 and fails * 2 > i:
                    bar.finish('stopped: the lookup service is not answering')
                    break
            if i % 20 == 0:
                json.dump(cache, open(path, 'w'))
            bar.update(i, c)
        else:
            bar.finish(f'{plural(len(todo), "place")} looked up')
        json.dump(cache, open(path, 'w'))
    return {c: cache[key(c)] for c in cells if key(c) in cache}


def place_label(info, home_cc):
    if not info:
        return ''
    place, country = info.get('place', ''), info.get('country', '')
    if not place:
        return country
    return place if info.get('cc') == home_cc or not country else f'{place}, {country}'


def safe_name(s, limit=60):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '-', s).strip(' .')
    return s[:limit].strip(' .') or 'Unknown'


# ================================================================= the plan

def fat_entries(name):
    return math.ceil(len(name.encode('utf-16-le')) / 2 / 13) + 1


def new_name(r, names):
    n = r['name']
    d = r['dt']
    if not d or names == 'keep' or DATE_PREFIX.match(n):
        return n
    if names == 'compact':
        return f'{d:%Y%m%d_%H%M%S}_{n}'
    return f'{d:%Y-%m-%d %H%M%S} {n}'


def make_events(items):
    """Group photos taken close together. Returns {id(row): folder name} for real events."""
    items = sorted(items, key=lambda r: r['dt'])
    groups, cur = [], []
    for r in items:
        if cur and (r['dt'] - cur[-1]['dt']).total_seconds() > EVENT_GAP_HOURS * 3600:
            groups.append(cur)
            cur = []
        cur.append(r)
    if cur:
        groups.append(cur)
    return [g for g in groups if len(g) >= EVENT_MIN_FILES]


def event_folder(g, place=''):
    a, b = g[0]['dt'], g[-1]['dt']
    if a.date() == b.date():
        name = f'{a:%Y-%m-%d}'
    elif a.year == b.year:
        name = f'{a:%Y-%m-%d} to {b:%m-%d}'
    else:
        name = f'{a:%Y-%m-%d} to {b:%Y-%m-%d}'
    return safe_name(f'{name} {place}' if place else name, 80)


def build_plan(run, by='year', names='dated', screenshots=False, videos=False, duplicates=False,
               places=None):
    """Work out every file's new place. Writes plan.csv. Returns (plan, info)."""
    run, p, meta, old_plan = load_run(run)
    state = journal_state(p['journal'])
    if any(s != 'home' for s in state.values()):
        raise Problem('files from this run were already moved; the plan can no longer change.')
    folder = meta['folder']
    rows = [r for r in load_scan(run) if not r['error']]
    places = places or {}

    # exact duplicates: keep the first, set the others aside
    first = {}
    for r in sorted(rows, key=lambda r: (r['dt'] is None, r['name'])):
        r['dup'] = r['sha256'] in first
        first.setdefault(r['sha256'], r)

    home_cc = collections.Counter(places[_cell(r['gps'])].get('cc') for r in rows
                                  if r['gps'] and _cell(r['gps']) in places).most_common(1)
    home_cc = home_cc[0][0] if home_cc else ''

    def label_of(r):
        return place_label(places.get(_cell(r['gps'])), home_cc) if r['gps'] else ''

    def side(r):  # files that leave the main tree
        if duplicates and r['dup']:
            return DUPES
        if screenshots and r['kind'] == 'screenshot':
            return SHOTS
        if videos and r['kind'] == 'video':
            return VIDS
        return ''

    events = {}
    if by == 'event':
        for g in make_events([r for r in rows if r['dt'] and not side(r)]):
            place = ''
            if places:
                common = collections.Counter(label_of(r) for r in g if label_of(r)).most_common(1)
                place = common[0][0] if common else ''
            fname = event_folder(g, place)
            for r in g:
                events[id(r)] = (f'{g[0]["dt"]:%Y}', fname)

    def folder_of(r):
        d = r['dt']
        root = side(r)
        if root == DUPES:
            return DUPES
        if not d:
            return f'{root}/{UNKNOWN}' if root else UNKNOWN
        y = f'{d:%Y}'
        if root:
            return f'{root}/{y}' + (f'/{d:%m} {MONTHS[d.month - 1]}' if by == 'month' else '')
        if by == 'flat':
            return ''
        if by == 'month':
            return f'{y}/{d:%m} {MONTHS[d.month - 1]}'
        if by == 'event':
            return '/'.join(events[id(r)]) if id(r) in events else y
        if by == 'location':
            return f'{y}/{safe_name(label_of(r))}' if label_of(r) else f'{y}/{NO_PLACE}'
        return y

    taken, plan = set(), []
    for r in rows:
        sub = folder_of(r)
        base = new_name(r, names)
        if sub == '' and base == r['name']:
            continue  # nothing would change for this file
        stem, ext = os.path.splitext(base)
        cand, k = base, 2
        key = lambda c: (sub + '/' + c).lower()
        while key(cand) in taken or (os.path.lexists(os.path.join(folder, sub, cand))
                                     and os.path.join(sub, cand) != r['name']):
            cand, k = f'{stem} ({k}){ext}', k + 1
        if len(cand) > 255:
            raise Problem(f'new name too long for the drive: {cand}')
        taken.add(key(cand))
        plan.append({'src': r['name'], 'dst': f'{sub}/{cand}' if sub else cand, 'size': r['size'],
                     'sha256': r['sha256'], 'date': r['date'], 'source': r['source'],
                     'orig_mtime': r['orig_mtime'], 'orig_crtime': r['orig_crtime']})
    plan.sort(key=lambda r: r['dst'].lower())
    for i, r in enumerate(plan, 1):
        r['id'] = str(i)

    # FAT32: one folder can hold only ~65k entries; refuse to fill one past 80 %
    per = collections.Counter()
    for r in plan:
        sub = os.path.dirname(r['dst'])
        per[sub] += fat_entries(os.path.basename(r['dst'])) + fat_entries('._' + os.path.basename(r['dst']))
    if by == 'flat':  # files staying behind still count
        moving = {r['src'] for r in plan}
        for n in os.listdir(folder):
            if n not in moving:
                per[''] += fat_entries(n)
    too_full = sorted(s or '(the folder itself)' for s, e in per.items()
                      if meta['fstype'] == 'msdos' and e > FAT_DIR_LIMIT * FAT_SAFE_SHARE)

    write_csv(p['plan'], PLAN_FIELDS, plan)
    meta.update(options={'by': by, 'names': names, 'screenshots': screenshots, 'videos': videos,
                         'duplicates': duplicates, 'places': bool(places)},
                refuse=too_full, planned=time.time())
    meta.pop('dates_done', None)
    meta.pop('verified', None)
    save_meta(run, meta)
    return plan, {'too_full': too_full, 'events': len(set(events.values()))}


def show_preview(plan, folder):
    section('The new layout')
    tops = collections.OrderedDict()
    for r in plan:
        parts = r['dst'].split('/')
        top = parts[0] if len(parts) > 1 else '(renamed in place)'
        t = tops.setdefault(top, [0, set()])
        t[0] += 1
        if len(parts) > 2:
            t[1].add(parts[1])
    say(f'    {st(os.path.basename(folder) + "/", WHITE, bold=True)}')
    items = list(tops.items())
    shown = items if len(items) <= 16 else items[:7] + [('…', None)] + items[-7:]
    for k, (name, t) in enumerate(shown):
        last = k == len(shown) - 1
        branch = st('└─ ' if last else '├─ ', TRACK)
        if t is None:
            say(f'    {branch}{st("…", DARK)}')
            continue
        sub = f'  in {plural(len(t[1]), "folder")}' if t[1] else ''
        say(f'    {branch}{st(name + "/", MINT)}'
            f'{" " * max(1, 18 - len(name))}{st(f"{t[0]:,}", WHITE)}{st(sub, GREY)}')
    subs = sorted({'/'.join(r['dst'].split('/')[:2]) for r in plan if r['dst'].count('/') >= 2
                   and r['dst'].split('/')[0] not in (SHOTS, VIDS, DUPES)})
    if subs:
        step = max(len(subs) // 4, 1)
        for s in subs[::step][:4]:
            note('· ' + s + '/')
        if len(subs) > 4:
            note(f'· … {plural(len(subs), "folder")} in all')
    say()
    picks = plan[:: max(len(plan) // 3, 1)][:3]
    for r in picks:
        say(f'    {st(r["src"][:38], GREY)}  {st("→", ACCENT, bold=True)}  {st(r["dst"], WHITE)}')


# =============================================================== the moving parts

class _Stop:
    requested = False


def _on_sigint(signum, frame):
    _Stop.requested = True


def apply_moves(run, only=None, label='Sorting'):
    """Move files as planned. Journaled before+after every move, resumable, never overwrites."""
    run, p, meta, plan = load_run(run)
    folder = meta['folder']
    check_folder_ready(folder, meta)
    if meta.get('refuse'):
        raise Problem(f'folders {", ".join(meta["refuse"])} would be too full for this drive. Plan again by month.')
    keep_awake()
    state = reconcile(folder, plan, p['journal'])
    todo = [r for r in plan if state.get(r['id'], 'home') == 'home'
            and (not only or r['dst'].split('/')[0] == only)]
    if not todo:
        return 0, sum(1 for r in plan if state.get(r['id']) != 'moved')

    spin = Spinner('Double-checking every file before moving')
    for k, r in enumerate(todo):
        src, dst = os.path.join(folder, r['src']), os.path.join(folder, r['dst'])
        if not os.path.isfile(src):
            spin.finish(False, 'Stopped before moving anything')
            raise Problem(f'{r["src"]} is gone since the scan. Nothing was changed. Scan again.')
        if os.path.getsize(src) != int(r['size']):
            spin.finish(False, 'Stopped before moving anything')
            raise Problem(f'{r["src"]} changed since the scan. Nothing was changed. Scan again.')
        if os.path.lexists(dst):
            spin.finish(False, 'Stopped before moving anything')
            raise Problem(f'{r["dst"]} already exists. Nothing was changed.')
        if k % 200 == 0:
            spin.tick(f'{k:,}/{len(todo):,}')
    spin.finish(None, '')  # all fine: nothing to say

    side = os.path.join(folder, SIDE, os.path.basename(run))
    os.makedirs(side, exist_ok=True)
    try:  # the dot hides it on a Mac; the flag hides it on Windows too
        os.chflags(os.path.join(folder, SIDE), stat.UF_HIDDEN)
    except (OSError, AttributeError):
        pass
    for k in ('plan', 'meta', 'report'):
        if os.path.exists(p[k]):
            shutil.copy2(p[k], side)
    for sub in sorted({os.path.dirname(r['dst']) for r in todo if os.path.dirname(r['dst'])}):
        os.makedirs(os.path.join(folder, sub), exist_ok=True)
    os.sync()

    _Stop.requested = False
    old = signal.signal(signal.SIGINT, _on_sigint)
    bar = Bar(label, len(todo))
    moved = 0
    try:
        with open_journal(p['journal']) as j:
            for r in todo:
                if _Stop.requested:
                    break
                src, dst = os.path.join(folder, r['src']), os.path.join(folder, r['dst'])
                fsync_append(j, f'START {r["id"]}')
                try:
                    move_no_overwrite(src, dst)
                except Exception as e:
                    fsync_append(j, f'FAIL {r["id"]} {e!r}')
                    os.sync()
                    raise Problem(f'moving {r["src"]} failed: {e}\n  {moved:,} files were moved before this, '
                                  'all logged. Run voto-sort again to continue, or undo.')
                if os.path.lexists(src) or not os.path.isfile(dst) or os.path.getsize(dst) != int(r['size']):
                    os.sync()
                    raise Problem(f'after moving {r["src"]} the result does not look right. Stopped.')
                fsync_append(j, f'DONE {r["id"]}')
                moved += 1
                if moved % BATCH == 0:
                    os.sync()
                bar.update(moved, r['dst'])
    finally:
        signal.signal(signal.SIGINT, old)
        os.sync()
        if os.path.exists(p['journal']):
            shutil.copy2(p['journal'], side)
            os.sync()
    if _Stop.requested:
        bar.finish(f'paused after {moved:,}')
        raise Problem(f'paused safely after {moved:,} moves. Run voto-sort again to continue.')
    bar.finish(f'{moved:,} moved')
    final = journal_state(p['journal'])
    return moved, sum(1 for r in plan if final.get(r['id']) != 'moved')


def set_dates(run):
    run, p, meta, plan = load_run(run)
    folder = meta['folder']
    check_folder_ready(folder, meta)
    keep_awake()
    state = reconcile(folder, plan, p['journal'])
    todo = [r for r in plan if r['date'] and state.get(r['id']) == 'moved']
    bar = Bar('Setting dates', len(todo))
    for n, r in enumerate(todo, 1):
        ts = time.mktime(dt.datetime.fromisoformat(r['date']).timetuple())
        set_times(os.path.join(folder, r['dst']), ts, ts)
        if n % BATCH == 0:
            os.sync()
        bar.update(n, r['dst'])
    os.sync()
    bar.finish(f'{len(todo):,} files dated')
    meta['dates_done'] = time.time()
    save_meta(run, meta)
    return len(todo)


def verify(run, health=True):
    run, p, meta, plan = load_run(run)
    folder = meta['folder']
    check_folder_ready(folder, meta)
    keep_awake()
    state = reconcile(folder, plan, p['journal'])
    total = sum(int(r['size']) for r in plan)
    bar = Bar('Verifying', total, unit='bytes')
    bad_files, done = [], 0
    for r in plan:
        path = os.path.join(folder, r['dst'] if state.get(r['id']) == 'moved' else r['src'])
        if not os.path.isfile(path):
            bad_files.append(f'missing  {path}')
            continue
        h = hashlib.sha256()
        try:
            with open(path, 'rb') as f:
                for chunk in iter(lambda: f.read(4 << 20), b''):
                    h.update(chunk)
                    done += len(chunk)
                    bar.update(done, r['dst'])
        except OSError as e:
            bad_files.append(f'unreadable  {path}  ({e.strerror})')
            continue
        if h.hexdigest() != r['sha256']:
            bad_files.append(f'changed  {path}')
    bar.finish(f'{len(plan) - len(bad_files):,}/{len(plan):,} identical')
    h = health_check(folder) if health else Health('skipped')
    good = not bad_files and h.status in ('ok', 'internal', 'skipped')
    if good:
        meta['verified'] = time.time()
        save_meta(run, meta)
    return bad_files, h


def remove_tree(path):
    """Delete a folder. On FAT drives macOS removes each file's ._ companion by itself,
    so a file that is already gone is fine."""
    def gone_ok(func, p, exc):
        if not issubclass(exc[0], FileNotFoundError):
            raise exc[1]
    shutil.rmtree(path, onerror=gone_ok)


def undo(run):
    run, p, meta, plan = load_run(run)
    folder = meta['folder']
    check_folder_ready(folder, meta)
    keep_awake()
    state = reconcile(folder, plan, p['journal'])
    back = [r for r in plan if state.get(r['id']) == 'moved'][::-1]
    bar = Bar('Putting back', len(back))
    n = 0
    old = signal.signal(signal.SIGINT, signal.SIG_IGN)  # finish undo once started
    try:
        with open_journal(p['journal']) as j:
            for r in back:
                src, dst = os.path.join(folder, r['src']), os.path.join(folder, r['dst'])
                fsync_append(j, f'UNDO-START {r["id"]}')
                try:
                    move_no_overwrite(dst, src)
                    set_times(src, float(r['orig_mtime']), r['orig_crtime'])
                except Exception as e:
                    fsync_append(j, f'FAIL {r["id"]} undo {e!r}')
                    os.sync()
                    raise Problem(f'putting back {r["dst"]} failed: {e}. Run undo again to continue.')
                fsync_append(j, f'UNDO-DONE {r["id"]}')
                n += 1
                if n % BATCH == 0:
                    os.sync()
                bar.update(n, r['src'])
    finally:
        signal.signal(signal.SIGINT, old)
        os.sync()
    bar.finish(f'{n:,} back where they were')
    dirs = set()
    for r in plan:
        d = os.path.dirname(r['dst'])
        while d:
            dirs.add(d)
            d = os.path.dirname(d)
    for sub in sorted(dirs, key=lambda d: d.count('/'), reverse=True):
        d = os.path.join(folder, sub)
        if os.path.isdir(d) and all(x.startswith('.') for x in os.listdir(d)):
            remove_tree(d)
    for side in (SIDE,) + OLD_SIDES:  # the run's copy inside the folder is no longer needed
        top = os.path.join(folder, side)
        copy = os.path.join(top, os.path.basename(run))
        if os.path.isdir(copy):
            remove_tree(copy)
        if os.path.isdir(top) and all(x.startswith('.') for x in os.listdir(top)):
            remove_tree(top)
    os.sync()
    meta.pop('dates_done', None)
    meta.pop('verified', None)
    save_meta(run, meta)
    return n


# ====================================================================== wizard

def ask_path():
    say(f'  {st("?", ACCENT, bold=True)} {st("Which folder?", WHITE, bold=True)} '
        f'{st("Drag it into this window, then press Enter", GREY)}')
    raw = input(f'  {st("❯", ACCENT, bold=True)} ').strip()
    if not raw:
        raise Quit
    if raw[0] in '\'"' and raw[-1] == raw[0]:
        raw = raw[1:-1]
    raw = re.sub(r'\\(.)', r'\1', raw)  # Terminal escapes spaces when you drag
    return os.path.expanduser(raw.rstrip())


def wizard_health(folder):
    """Health check with the fixes a person can choose. Returns a short status for the log."""
    while True:
        h = health_check(folder)
        if h.status == 'internal':
            ok("On the Mac's own disk, no drive check needed")
            return 'internal'
        if h.status == 'ok':
            return 'ok'
        if h.status == 'busy':
            spot = 'mds' in h.holder or not h.holder
            if spot:
                warn('Spotlight is holding the drive open, so macOS cannot check it.')
                note('Fix: System Settings → Spotlight → Search Privacy → + → pick this drive')
            else:
                warn(f'{h.holder} has the drive open. Close it (and Finder windows on the drive).')
            c = choose('What now?', [{'label': 'Try again'},
                                     {'label': 'Skip the health check', 'desc': 'not recommended'},
                                     {'label': 'Stop'}])
            if c == 1:
                return 'skipped'
            if c == 2:
                raise Quit
            continue
        if h.status == 'issues':
            for i in h.issues[:8]:
                note('· ' + i)
            if len(h.issues) > 8:
                note(f'· … and {len(h.issues) - 8} more')
            note("These are in the drive's own records, not in your photos.")
            c = choose('What now?', [
                {'label': 'Repair them', 'desc': "recommended · macOS fixes only those records"},
                {'label': 'Continue without repairing'},
                {'label': 'Stop'}])
            if c == 1:
                return 'issues-ignored'
            if c == 2:
                raise Quit
            r = health_check(folder, repair=True)
            for i in r.issues[:8]:
                note('· ' + i)
            continue  # check again after the repair
        bad('macOS could not check the drive:')
        for line in h.text.strip().splitlines()[-4:]:
            note(line)
        c = choose('What now?', [{'label': 'Try again'}, {'label': 'Skip the health check'}, {'label': 'Stop'}])
        if c == 1:
            return 'skipped'
        if c == 2:
            raise Quit


def wizard_plan(run, summary):
    """Ask how to sort, show the preview, loop until the person is happy. Returns the plan."""
    meta = load_meta(run)
    rows = [r for r in load_scan(run) if not r['error']]
    fat = meta['fstype'] == 'msdos'
    while True:
        section('How should it be sorted?')
        flat_off = None
        if fat and len(rows) * 7 > FAT_DIR_LIMIT * FAT_SAFE_SHARE:
            flat_off = 'too many files for one folder on this FAT32 drive'
        loc_off = None if summary['gps'] else 'no photo here has a location'
        modes = [
            {'label': 'By year', 'desc': '2023/… · recommended'},
            {'label': 'By year and month', 'desc': '2023/05 May/…'},
            {'label': 'By event', 'desc': 'a folder per trip or party'},
            {'label': 'By location', 'desc': '2023/Lisbon/…', 'off': loc_off},
            {'label': 'Just rename', 'desc': 'no new folders', 'off': flat_off},
        ]
        by = ['year', 'month', 'event', 'location', 'flat'][choose('Sort by', modes)]

        places = None
        if by in ('event', 'location') and summary['gps']:
            queries = place_queries(rows)
            cache_path = os.path.join(CACHE_HOME, 'places.json')
            cached = json.load(open(cache_path)) if os.path.exists(cache_path) else {}
            new = [c for c, q in queries.items() if '%.2f,%.2f' % q not in cached]
            if not new:  # all known from earlier runs: nothing is sent
                places = lookup_places(queries)
            elif (note(f'Sends rough locations (about 1 km) to OpenStreetMap, nothing else · '
                       f'{plural(len(new), "lookup")}, about {fmt_dur(len(new) * 1.1)}')
                  or confirm('Look up place names online?', default=(by == 'location'))):
                places = lookup_places(queries)
            elif by == 'location':
                warn('Sorting by location needs place names. Pick another way.')
                continue

        extras_opts = [
            {'label': 'Screenshots in their own folder', 'desc': f'{summary["kinds"]["screenshot"]:,} found',
             'on': summary['kinds']['screenshot'] > 0,
             'off': None if summary['kinds']['screenshot'] else 'none found'},
            {'label': 'Videos in their own folder', 'desc': f'{summary["kinds"]["video"]:,} found',
             'off': None if summary['kinds']['video'] else 'none found'},
            {'label': 'Set exact duplicates aside', 'desc': f'{plural(summary["dupes"], "copy", "copies")} '
             '· nothing is deleted', 'on': summary['dupes'] > 0,
             'off': None if summary['dupes'] else 'none found'},
        ]
        extras = set(pick_many('Extras', extras_opts))

        styles = [('dated', '2023-05-14 183207 IMG_1234.jpeg', 'recommended'),
                  ('compact', '20230514_183207_IMG_1234.jpeg', 'Android style'),
                  ('keep', 'IMG_1234.jpeg', 'original names')]
        name_opts = [{'label': s[1], 'desc': s[2]} for s in styles]
        if by == 'flat':
            name_opts[2]['off'] = 'nothing would change'
        names = styles[choose('File names', name_opts)][0]

        spin = Spinner('Planning')
        spin.tick()
        plan, info = build_plan(run, by=by, names=names, screenshots=0 in extras, videos=1 in extras,
                                duplicates=2 in extras, places=places)
        spin.finish(True, f'Planned {plural(len(plan), "file")}'
                    + (f' in {plural(info["events"], "event")}' if by == 'event' else ''))
        if info['too_full']:
            warn(f'{", ".join(info["too_full"])} would hold too many files for FAT32. Pick another way.')
            continue
        show_preview(plan, meta['folder'])
        say()
        c = choose('Ready?', [
            {'label': 'Start with a small test batch', 'desc': 'recommended'},
            {'label': 'Sort everything now'},
            {'label': 'Change the options'},
            {'label': 'Save the plan and stop', 'desc': 'nothing is moved'}])
        if c == 2:
            continue
        if c == 3:
            say()
            ok('Plan saved. Nothing was moved.')
            note(f'Later: voto-sort apply "{run}"')
            raise Quit
        return plan, c == 0


def test_batch_folder(plan):
    counts = collections.Counter(r['dst'].split('/')[0] for r in plan if '/' in r['dst'])
    small = [(c, f) for f, c in counts.items() if f not in (UNKNOWN, DUPES)]
    if not small:
        return None
    small.sort()
    for c, f in small:
        if c >= 5:
            return f
    return small[-1][1]


def finish_run(run, t0):
    """Dates, verify, and the closing summary."""
    section('Finishing')
    set_dates(run)
    bad_files = []
    if confirm('Check every file against its fingerprint?', default=True, extra='recommended'):
        bad_files, h = verify(run)
        if bad_files:
            bad(f'{plural(len(bad_files), "file")} did not match:')
            for b in bad_files[:20]:
                note(b)
        if h.status == 'issues':
            warn('The drive check found problems after sorting:')
            for i in h.issues[:8]:
                note('· ' + i)
        elif h.status == 'busy':
            warn('The final drive check could not run (the drive was busy). Files were all checked.')
    meta, plan, moved = run_progress(run)
    folders = {os.path.dirname(r['dst']) for r in plan if os.path.dirname(r['dst'])}
    say()
    w = min(width() - 4, 64)
    say('  ' + st('━' * w, MINT))
    say(f'  {st("  ✦  All sorted", ACCENT, bold=True)}' if not bad_files else f'  {st("  ▲  Sorted, with problems above", YELLOW, bold=True)}')
    say(f'     {st(f"{moved:,}", WHITE, bold=True)} {st("files into", GREY)} '
        f'{st(f"{len(folders):,}", WHITE, bold=True)} {st("folders in", GREY)} {st(fmt_dur(time.time() - t0), WHITE, bold=True)}'
        + (f'{st(" · every file verified", GREY)}' if meta.get('verified') else ''))
    undo_cmd = f'voto-sort undo "{run}"'
    say(f'     {st("Changed your mind?", GREY)} {st(undo_cmd, CYAN)}')
    say('  ' + st('━' * w, MINT))
    say()


def wizard(folder=None):
    t0 = time.time()
    banner()
    if not T.interactive:
        raise Problem('the guided mode needs a Terminal window. For scripts, see voto-sort --help.')
    if not folder:
        say()
        folder = ask_path()
    folder = os.path.abspath(os.path.expanduser(folder))
    if not os.path.isdir(folder):
        raise Problem(f'{folder} is not a folder.')
    mnt, dev, fs = volume_of(folder)
    du = shutil.disk_usage(folder)
    say()
    say(f'    {st("Folder", GREY)}  {st(folder, WHITE, bold=True)}')
    drive = "Mac's own disk" if is_internal(mnt) else os.path.basename(mnt)
    say(f'    {st("Drive ", GREY)}  {st(drive, WHITE)} {st("·", DARK)} {st(fs_name(fs), GREY)} '
        f'{st("·", DARK)} {st(human(du.free) + " free", GREY)}')

    # an earlier run on this folder that did not finish?
    for run in reversed(all_runs()):
        try:
            meta, plan, moved = run_progress(run)
        except Exception:
            continue
        if meta.get('folder') != folder or not plan:
            continue
        if 0 < moved < len(plan) or (moved == len(plan) and not meta.get('verified')):
            section('Unfinished sorting found')
            say(f'    {st(f"{moved:,} of {len(plan):,}", WHITE, bold=True)} '
                f'{st("files were moved in an earlier run on", GREY)} {st(time.strftime("%d %b %H:%M", time.localtime(meta["created"])), WHITE)}')
            c = choose('What now?', [
                {'label': 'Continue where it stopped', 'desc': 'recommended'},
                {'label': 'Undo that run', 'desc': 'everything back as it was'},
                {'label': 'Leave it and stop'}])
            if c == 2:
                raise Quit
            if c == 1:
                undo(run)
                ok('Everything from that run is back where it was.')
                return
            if moved < len(plan):
                apply_moves(run)
            finish_run(run, t0)
            return
        break

    media, other, subdirs = list_media(folder)
    if not media:
        say()
        ok('Nothing to sort here: no photos or videos directly in this folder.')
        if subdirs:
            note('Subfolders: ' + ', '.join(subdirs[:12]) + (' …' if len(subdirs) > 12 else ''))
        return
    total = sum(os.path.getsize(os.path.join(folder, n)) for n in media)
    say(f'    {st("Found ", GREY)}  {st(plural(len(media), "photo or video", "photos and videos"), WHITE, bold=True)} '
        f'{st("·", DARK)} {st(human(total), GREY)}'
        + (f' {st("·", DARK)} {st(plural(len(subdirs), "subfolder") + " left alone", GREY)}' if subdirs else ''))

    section('Health check')
    health = 'skipped'
    if is_internal(mnt):
        ok("On the Mac's own disk, no drive check needed")
        health = 'internal'
    elif confirm('Check the drive is healthy first?', default=True, extra='recommended'):
        health = wizard_health(folder)

    section('Reading every file')
    note('Read only, nothing is changed')
    run = scan(folder, health)
    rows = load_scan(run)
    summary = summarize(rows)
    show_summary(summary)

    plan, test_first = wizard_plan(run, summary)

    while on_battery():
        warn('The Mac is running on battery.')
        c = choose('Plug it in?', [{'label': 'Plugged in, check again', 'desc': 'recommended'},
                                   {'label': 'Continue on battery'}, {'label': 'Stop'}])
        if c == 1:
            break
        if c == 2:
            raise Quit

    section('Sorting')
    if test_first:
        tf = test_batch_folder(plan)
        if tf:
            moved, left = apply_moves(run, only=tf, label=f'Test: {tf}')
            ok(f'{plural(moved, "file")} moved into {tf}/ · opened in Finder')
            subprocess.run(['open', os.path.join(folder, tf)], stderr=subprocess.DEVNULL)
            c = choose('How does it look?', [
                {'label': 'Looks good, sort the rest'},
                {'label': 'Undo the test batch'},
                {'label': 'Stop here', 'desc': 'continue later'}])
            if c == 1:
                undo(run)
                ok('Test batch is back where it was.')
                return
            if c == 2:
                raise Quit
    apply_moves(run)
    finish_run(run, t0)


# ======================================================================== CLI

def cmd_scan(a):
    banner()
    folder = os.path.abspath(os.path.expanduser(a.folder))
    health = 'skipped'
    if not a.no_health:
        h = health_check(folder)
        health = h.status
        if h.status in ('issues', 'failed', 'busy'):
            for i in h.issues:
                note('· ' + i)
            raise Problem('the drive check did not pass. Fix it first (or use --no-health). Nothing was changed.')
    run = scan(folder, health)
    show_summary(summarize(load_scan(run)))
    say()
    ok(f'Scan saved: {run}')
    note(f'Next: voto-sort plan "{run}" --by year')
    return run


def cmd_plan(a):
    places = None
    if a.places:
        rows = load_scan(os.path.abspath(a.run))
        places = lookup_places(place_queries(rows))
    plan, info = build_plan(a.run, by=a.by, names=a.names, screenshots=a.screenshots, videos=a.videos,
                            duplicates=a.duplicates, places=places)
    run, p, meta, _ = load_run(a.run)
    show_preview(plan, meta['folder'])
    if info['too_full']:
        raise Problem(f'{", ".join(info["too_full"])} would be too full for FAT32. Try --by month.')
    say()
    tf = test_batch_folder(plan)
    note(f'Next: voto-sort apply "{run}"' + (f' --only "{tf}"   (a small test batch)' if tf else ''))


def cmd_apply(a):
    run, p, meta, plan = load_run(a.run)
    if not plan:
        raise Problem('no plan yet. Run: voto-sort plan RUN')
    if on_battery() and not a.allow_battery:
        raise Problem('the Mac is on battery. Plug it in (or use --allow-battery).')
    moved, left = apply_moves(run, only=a.only)
    if left:
        note(f'{left:,} still to go. Next: voto-sort apply "{run}"')
    else:
        note(f'All moved. Next: voto-sort dates "{run}"')


def cmd_dates(a):
    set_dates(a.run)
    note(f'Next: voto-sort verify "{os.path.abspath(a.run)}"')


def cmd_verify(a):
    bad_files, h = verify(a.run, health=not a.no_health)
    for b in bad_files[:50]:
        bad(b)
    for i in h.issues:
        note('· ' + i)
    if bad_files or h.status in ('issues', 'failed', 'busy'):
        raise Problem('verify found problems (see above).')
    ok('Everything checks out.')


def cmd_undo(a):
    run = a.run
    if not run:
        runs = [r for r in all_runs() if run_progress(r)[2] > 0]
        if not runs:
            raise Problem('no run with moved files was found.')
        opts = []
        for r in runs:
            meta, plan, moved = run_progress(r)
            opts.append({'label': os.path.basename(r), 'desc': f'{moved:,} moved · {meta["folder"]}'})
        run = runs[choose('Undo which run?', opts, default=len(runs) - 1)]
    meta, plan, moved = run_progress(run)
    if not moved:
        ok('Nothing to undo in that run.')
        return
    say(f'    {st(meta["folder"], WHITE, bold=True)}  {st(os.path.basename(run), GREY)}')
    if T.interactive and not confirm(f'Put {plural(moved, "file")} in this folder back as they were?', default=False):
        raise Quit
    undo(run)
    ok('Everything is back where it was.')


def cmd_status(a):
    run, p, meta, plan = load_run(a.run)
    state = journal_state(p['journal'])
    by = collections.OrderedDict()
    for r in plan:
        top = r['dst'].split('/')[0] if '/' in r['dst'] else '(renamed in place)'
        by.setdefault(top, [0, 0])
        by[top][0] += 1
        by[top][1] += state.get(r['id']) == 'moved'
    say(f'  {st(meta["folder"], WHITE, bold=True)}  {st(str(meta.get("options", "")), GREY)}')
    for top, (n, m) in by.items():
        say(f'    {top:<22} {m:>7,}/{n:,} moved')
    loose = [i for i, s in state.items() if s in ('start', 'undo-start')]
    if loose:
        warn(f'{len(loose)} move(s) were in progress when a run stopped; the next command settles them.')
    for k in ('dates_done', 'verified'):
        if meta.get(k):
            ok(f'{k.replace("_", " ")} {time.strftime("%d %b %H:%M", time.localtime(meta[k]))}')


def cmd_runs(a):
    runs = all_runs()
    if not runs:
        ok('No runs yet.')
        return
    for r in runs:
        meta, plan, moved = run_progress(r)
        state = 'verified' if meta.get('verified') else ('moved' if plan and moved == len(plan) else
                                                         f'{moved:,}/{len(plan):,} moved' if plan else 'scanned')
        say(f'  {st(os.path.basename(r), WHITE, bold=True)}  {st(state, CYAN)}  {st(meta["folder"], GREY)}')
        note(r)


def cmd_check(a):
    """photo-sort 1.x compatibility: scan + plan by year."""
    a.no_health = a.no_disk_check
    run = cmd_scan(a)
    build_plan(run, by=a.by)
    ok('Planned by ' + a.by)


COMMANDS = ('scan', 'plan', 'apply', 'dates', 'verify', 'undo', 'status', 'runs', 'check')


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if not argv or (argv[0] not in COMMANDS and not argv[0].startswith('-')):
            wizard(argv[0] if argv else None)
            return 0
        ap = argparse.ArgumentParser(prog='voto-sort', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
        ap.add_argument('--version', action='version', version=f'voto-sort {VERSION}')
        sp = ap.add_subparsers(dest='cmd')
        c = sp.add_parser('scan')
        c.add_argument('folder')
        c.add_argument('--no-health', action='store_true')
        c = sp.add_parser('plan')
        c.add_argument('run')
        c.add_argument('--by', choices=['year', 'month', 'event', 'location', 'flat'], default='year')
        c.add_argument('--names', choices=['dated', 'compact', 'keep'], default='dated')
        for flag in ('--screenshots', '--videos', '--duplicates', '--places'):
            c.add_argument(flag, action='store_true')
        c = sp.add_parser('apply')
        c.add_argument('run')
        c.add_argument('--only')
        c.add_argument('--allow-battery', action='store_true')
        sp.add_parser('dates').add_argument('run')
        c = sp.add_parser('verify')
        c.add_argument('run')
        c.add_argument('--no-health', action='store_true')
        sp.add_parser('undo').add_argument('run', nargs='?')
        sp.add_parser('status').add_argument('run')
        sp.add_parser('runs')
        c = sp.add_parser('check')
        c.add_argument('folder')
        c.add_argument('--by', choices=['year', 'month'], default='year')
        c.add_argument('--no-disk-check', action='store_true')
        a = ap.parse_args(argv)
        if not a.cmd:
            ap.print_help()
            return 0
        {'scan': cmd_scan, 'plan': cmd_plan, 'apply': cmd_apply, 'dates': cmd_dates, 'verify': cmd_verify,
         'undo': cmd_undo, 'status': cmd_status, 'runs': cmd_runs, 'check': cmd_check}[a.cmd](a)
        return 0
    except Problem as e:
        say()
        bad(st(str(e), WHITE))
        return 1
    except (Quit, KeyboardInterrupt, EOFError):
        cursor(True)
        say()
        say(f'  {st("■", GREY)} {st("Stopped. Nothing more was changed.", GREY)}')
        return 130


if __name__ == '__main__':
    sys.exit(main())
