#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""
voto-sort - put phone photos and videos back in the order you took them. Safely.

The guided way (recommended):
    voto-sort "/Volumes/MY DRIVE/Photos"
    voto-sort                      then drag a folder into the window
    voto-sort -m FOLDER FOLDER ... [--into FOLDER]
                                   merge folders (and everything inside them) into one sorted folder

Step by step (for scripts):
    voto-sort scan   FOLDER [--no-health]   read-only: health check, dates, fingerprints
    voto-sort scan   FOLDER FOLDER ... [--into FOLDER]   the same, for a merge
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
except ImportError:  # Windows
    termios = tty = None
try:
    import msvcrt
except ImportError:  # macOS/Linux
    msvcrt = None

try:
    from PIL import Image
except ImportError:  # optional: the built-in reader below handles JPEG, HEIC, PNG, TIFF
    Image = None

VERSION = '2.2.2'
try:
    START_CWD = os.getcwd()  # where the Terminal was when voto-sort started
except OSError:
    START_CWD = ''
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
# File names the system gives us may not be valid text (Linux: any bytes). Keep them exact in our files.
FS_ERRORS = 'surrogatepass' if os.name == 'nt' else 'surrogateescape'


class Problem(Exception):
    """Something the person needs to know about; nothing more was changed."""


class Quit(Exception):
    """The person chose to stop."""


# =================================================================== terminal UI

class _Term:
    pass


T = _Term()


def _windows_console():
    """Let the Windows console show colours, and never crash on characters like ✔ or ━
    (or, on Linux, on file names that are not valid UTF-8)."""
    if os.name != 'nt':
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(errors='replace')
            except (AttributeError, ValueError):
                pass
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, ValueError):
            pass
    try:
        k32 = ctypes.windll.kernel32
        k32.GetStdHandle.restype = ctypes.c_void_p
        k32.GetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        k32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        h = k32.GetStdHandle(-11)  # stdout
        mode = ctypes.c_uint32()
        if k32.GetConsoleMode(h, ctypes.byref(mode)):
            k32.SetConsoleMode(h, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        k32.SetConsoleOutputCP(65001)
    except Exception:
        pass


def _term_setup():
    _windows_console()
    T.tty_out = sys.stdout.isatty()
    T.interactive = T.tty_out and sys.stdin.isatty() and (termios is not None or msvcrt is not None)
    T.color = (T.tty_out or os.environ.get('FORCE_COLOR')) and 'NO_COLOR' not in os.environ \
        and os.environ.get('TERM', '') != 'dumb'
    T.true = os.environ.get('COLORTERM', '').lower() in ('truecolor', '24bit') or \
        os.environ.get('TERM_PROGRAM', '') in ('iTerm.app', 'WezTerm', 'vscode', 'ghostty', 'WarpTerminal') or \
        'WT_SESSION' in os.environ  # Windows Terminal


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


def verb(n, one, many):
    """'is' or 'are', 'was' or 'were': to go with plural(n, ...)."""
    return one if n == 1 else many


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


WIN_KEYS = {'H': 'up', 'P': 'down', 'M': 'right', 'K': 'left'}


def read_key():
    if termios is None:  # Windows
        ch = msvcrt.getwch()
        if ch in ('\x00', '\xe0'):  # arrows come as two characters
            return WIN_KEYS.get(msvcrt.getwch(), '')
        if ch in ('\x03', '\x04', '\x1a'):
            raise KeyboardInterrupt
        return {'\r': 'enter', '\n': 'enter', ' ': 'space', '\t': 'down', '\x1b': 'esc'}.get(ch, ch.lower())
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
    """A progress bar with speed and time left."""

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
# macOS, Linux and Windows each do these differently. Everything else is plain Python.

MAC, LINUX, WINDOWS = sys.platform == 'darwin', sys.platform.startswith('linux'), os.name == 'nt'
JUNK = {'.DS_Store', 'Thumbs.db', 'desktop.ini', '.directory'}  # files systems leave in folders by themselves


def sync():
    """Flush everything to the drive. (Windows has no global flush; the log is flushed per line.)"""
    if hasattr(os, 'sync'):
        os.sync()


def only_junk(d):
    """Does this folder hold nothing but files the system made by itself (.DS_Store, ._ companions)?
    Hidden files and folders a person or an app put there do not count as junk."""
    return all((x in JUNK or x.startswith('._')) and os.path.isfile(os.path.join(d, x))
               for x in os.listdir(d))


def load_json(path, default):
    """Read one of our small JSON files; a missing or damaged one gives the default."""
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    """Write a JSON file so that a crash leaves either the old or the new one, never half."""
    with open(path + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(obj, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + '.tmp', path)


def open_in_file_manager(path):
    try:
        if WINDOWS:
            os.startfile(path)
        else:
            subprocess.run(['open' if MAC else 'xdg-open', path],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except (OSError, AttributeError):
        return False


FILE_MANAGER = 'Finder' if MAC else 'Explorer' if WINDOWS else 'the file manager'


def keep_awake():
    """Stop the computer from sleeping while files move."""
    try:
        if MAC:
            subprocess.Popen(['caffeinate', '-ims', '-w', str(os.getpid())],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif WINDOWS:
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)  # CONTINUOUS | SYSTEM_REQUIRED
        elif shutil.which('systemd-inhibit'):
            subprocess.Popen(['systemd-inhibit', '--what=sleep:idle', '--who=voto-sort', '--why=Sorting photos',
                              'tail', f'--pid={os.getpid()}', '-f', '/dev/null'],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def on_battery():
    try:
        if MAC:
            out = subprocess.run(['pmset', '-g', 'batt'], capture_output=True, text=True).stdout
            return "'Battery Power'" in out
        if WINDOWS:
            class _Power(ctypes.Structure):
                _fields_ = [('ac', ctypes.c_ubyte), ('flag', ctypes.c_ubyte), ('pct', ctypes.c_ubyte),
                            ('saver', ctypes.c_ubyte), ('life', ctypes.c_ulong), ('full', ctypes.c_ulong)]
            ps = _Power()
            return bool(ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(ps))) and ps.ac == 0
        base = '/sys/class/power_supply'

        def read(*parts):
            with open(os.path.join(base, *parts)) as f:
                return f.read().strip()
        mains = [read(n, 'online') == '1' for n in os.listdir(base)
                 if read(n, 'type') == 'Mains' and os.path.exists(os.path.join(base, n, 'online'))]
        return bool(mains) and not any(mains)
    except Exception:
        return False


_FS = {'msdos': 'msdos', 'vfat': 'msdos', 'fat': 'msdos', 'fat32': 'msdos', 'fat16': 'msdos',
       'exfat': 'exfat', 'ntfs': 'ntfs', 'ntfs3': 'ntfs', 'fuseblk': 'ntfs'}


def volume_of(path):
    """(mountpoint, device, fstype) of the volume holding path. FAT is always called 'msdos'."""
    path = os.path.realpath(path)
    if WINDOWS:
        drive = os.path.splitdrive(path)[0]
        mnt = drive + '\\'
        fs = ctypes.create_unicode_buffer(64)
        ok_ = ctypes.windll.kernel32.GetVolumeInformationW(mnt, None, 0, None, None, None, fs, 64)
        name = fs.value.lower() if ok_ else ''
        return mnt, drive, _FS.get(name, name)
    best = ('/', '', '')
    for dev, mnt, fs in _mount_table():
        if (path == mnt or path.startswith(mnt.rstrip('/') + '/')) and len(mnt) >= len(best[0]):
            best = (mnt, dev, _FS.get(fs, fs))
    return best


def _mount_table():
    """[(device, mountpoint, fstype)] of everything mounted (macOS and Linux)."""
    if MAC:
        out = subprocess.run(['mount'], capture_output=True, text=True).stdout
        return [m.groups() for m in (re.match(r'^(\S+) on (.+) \(([^,)]+)', l) for l in out.splitlines()) if m]
    mounts = []
    unesc = lambda s: re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), s)
    with open('/proc/mounts') as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 3:
                mounts.append((unesc(parts[0]), unesc(parts[1]), parts[2]))
    return mounts


_NOT_DRIVES = {'nfs', 'nfs4', 'smbfs', 'cifs', 'afpfs', 'webdav', 'autofs', 'devfs', 'proc', 'sysfs',
               'tmpfs', 'fuse.sshfs', 'cgroup', 'cgroup2', 'overlay', 'squashfs'}


def mountpoints():
    """Where local drives are mounted right now (network shares are left out: they can hang)."""
    if WINDOWS:
        k32 = ctypes.windll.kernel32
        bits = k32.GetLogicalDrives()
        roots = [f'{chr(65 + k)}:\\' for k in range(26) if bits >> k & 1]
        return [r for r in roots if k32.GetDriveTypeW(r) in (2, 3)]  # removable, fixed
    return [mnt for _, mnt, fs in _mount_table() if fs not in _NOT_DRIVES]


def drive_id(mnt):
    """The drive's own serial number / UUID, the same wherever and under whatever name it is mounted.
    '' when the system does not tell."""
    try:
        if MAC:
            import plistlib
            out = subprocess.run(['diskutil', 'info', '-plist', mnt], capture_output=True, timeout=30).stdout
            return str(plistlib.loads(out).get('VolumeUUID') or '')
        if WINDOWS:
            serial = ctypes.c_uint32()
            if ctypes.windll.kernel32.GetVolumeInformationW(mnt, None, 0, ctypes.byref(serial), None, None, None, 0):
                return f'{serial.value:08X}'
            return ''
        dev = next((d for d, m, _ in _mount_table() if m == mnt), '')
        if dev.startswith('/dev/') and os.path.isdir('/dev/disk/by-uuid'):
            real = os.path.realpath(dev)
            for n in os.listdir('/dev/disk/by-uuid'):
                if os.path.realpath(os.path.join('/dev/disk/by-uuid', n)) == real:
                    return n
    except Exception:
        pass
    return ''


def volume_label(mnt):
    if WINDOWS:
        buf = ctypes.create_unicode_buffer(261)
        if ctypes.windll.kernel32.GetVolumeInformationW(mnt, buf, 261, None, None, None, None, 0) and buf.value:
            return f'{buf.value} ({mnt.rstrip(chr(92))})'
        return mnt.rstrip('\\')
    return os.path.basename(mnt.rstrip('/')) or mnt


def fs_name(fs):
    return {'msdos': 'FAT32', 'exfat': 'exFAT', 'apfs': 'APFS', 'hfs': 'Mac OS Extended',
            'ntfs': 'NTFS', 'ext4': 'ext4', 'btrfs': 'Btrfs'}.get(fs, fs or 'unknown')


def is_internal(mnt):
    """Is this the computer's own disk (no drive check needed or possible)?"""
    if MAC:
        return mnt == '/' or mnt.startswith('/System/')
    if WINDOWS:
        return mnt.rstrip('\\').upper() == os.environ.get('SystemDrive', 'C:').upper()
    return not mnt.startswith(('/media/', '/mnt/', '/run/media/'))


OWN_DISK = "the Mac's own disk" if MAC else "this computer's own disk"
COMPUTER = 'Mac' if MAC else 'computer'

_libc = None
if MAC:
    _libc = ctypes.CDLL('libc.dylib', use_errno=True)
elif LINUX:
    try:
        _libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        pass


def move_no_overwrite(src, dst):
    """Rename src -> dst; never overwrite. Same volume only, so no data is copied."""
    if MAC:
        if _libc.renamex_np(os.fsencode(src), os.fsencode(dst), 0x4) == 0:  # RENAME_EXCL
            return
        err = ctypes.get_errno()
        if err not in (45, 78):  # anything but "not supported here"
            raise OSError(err, os.strerror(err), src)
    elif LINUX and _libc is not None and hasattr(_libc, 'renameat2'):
        if _libc.renameat2(-100, os.fsencode(src), -100, os.fsencode(dst), 1) == 0:  # RENAME_NOREPLACE
            return
        err = ctypes.get_errno()
        if err not in (22, 38, 95):  # anything but "not supported here"
            raise OSError(err, os.strerror(err), src)
    elif WINDOWS:
        os.rename(src, dst)  # Windows itself refuses to replace an existing file here
        return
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
    """Set the file's 'Date Created' (macOS and Windows; Linux has no way to set it)."""
    if MAC:
        al = _AttrList(5, 0, 0x00000200, 0, 0, 0, 0)  # ATTR_CMN_CRTIME
        t = _Timespec(int(ts), 0)
        if _libc.setattrlist(os.fsencode(path), ctypes.byref(al), ctypes.byref(t), ctypes.sizeof(t), 0) != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), path)
    elif WINDOWS:
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k32.CreateFileW.restype = wintypes.HANDLE
        ft_p = ctypes.POINTER(wintypes.FILETIME)
        k32.SetFileTime.argtypes = [wintypes.HANDLE, ft_p, ft_p, ft_p]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.CreateFileW(path, 0x100, 0x7, None, 3, 0x02000000, None)  # WRITE_ATTRIBUTES, OPEN_EXISTING
        if h in (None, wintypes.HANDLE(-1).value):
            raise ctypes.WinError()
        try:
            v = int(ts * 10_000_000) + 116444736000000000  # 100ns ticks since 1601
            ft = wintypes.FILETIME(v & 0xFFFFFFFF, v >> 32)
            if not k32.SetFileTime(h, ctypes.byref(ft), None, None):
                raise ctypes.WinError()
        finally:
            k32.CloseHandle(h)


def created_time(s):
    """A file's 'Date Created' from os.stat, or '' where the system doesn't keep one."""
    if hasattr(s, 'st_birthtime'):
        return s.st_birthtime
    return s.st_ctime if WINDOWS else ''  # on Windows st_ctime is the creation time


def set_times(path, ts_m, ts_c):
    s = os.stat(path)
    os.utime(path, (s.st_atime, ts_m))
    if ts_c not in ('', None):
        set_created(path, float(ts_c))


def hide(path):
    """The leading dot hides it on Mac and Linux; Windows needs the hidden flag."""
    try:
        if WINDOWS:
            ctypes.windll.kernel32.SetFileAttributesW(path, 0x2)  # FILE_ATTRIBUTE_HIDDEN
        elif hasattr(os, 'chflags'):
            os.chflags(path, stat.UF_HIDDEN)
    except Exception:
        pass


def drive_total(mnt):
    try:
        return shutil.disk_usage(mnt).total
    except OSError:
        return 0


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
            with open(path, 'a', encoding='utf-8') as f:
                fsync_append(f, '')
    return open(path, 'a', encoding='utf-8')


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
    size = drive_total(mnt)
    return f'{volume_label(mnt)}|{size}', size


def _check_times():
    return load_json(CHECK_TIMES, {})


def _save_check_time(key, secs):
    times = _check_times()
    times[key] = round(secs, 1)
    try:
        os.makedirs(CACHE_HOME, exist_ok=True)
        save_json(CHECK_TIMES, times)
    except OSError:
        pass


# Linux and Windows: a read-only check with the system's own tool. It needs admin rights,
# so without them voto-sort says how to run it, and carries on.
LINUX_CHECK = {'msdos': (['fsck.fat', 'fsck.vfat', 'dosfsck'], '-n', '-a', 'dosfstools'),
               'exfat': (['fsck.exfat'], '-n', '-y', 'exfatprogs'),
               'ntfs': (['ntfsfix'], '-n', '', 'ntfs-3g')}


def _is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin()) if WINDOWS else os.geteuid() == 0
    except Exception:
        return False


def _check_cmd(mnt, dev, fs):
    """(command to run, how to check by hand, how to repair by hand, why it can't run now or '')"""
    if WINDOWS:
        drive = mnt.rstrip('\\')
        why = '' if _is_admin() else 'needs a terminal opened as administrator'
        return ['chkdsk', drive], f'chkdsk {drive}', f'chkdsk {drive} /f', why
    tools, check, fix, pkg = LINUX_CHECK.get(fs, ([], '', '', ''))
    if not tools:
        return None, '', '', f'no checker for {fs_name(fs)} drives'
    tool = next((t for t in tools if shutil.which(t) or os.path.exists('/sbin/' + t)), None)
    by_hand = f'sudo {tools[0]} {check} {dev}'
    repair = f'sudo umount {dev} && sudo {tools[0]} {fix} {dev}' if fix else ''
    if not tool:
        return None, by_hand, repair, f'install {pkg} first'
    if not os.access(dev, os.R_OK):
        return None, by_hand, repair, 'needs admin rights'
    return [shutil.which(tool) or '/sbin/' + tool, check, dev], by_hand, repair, ''


# Linux marks a mounted FAT drive as 'in use' (the dirty bit, and byte 65 of the FAT32 boot
# sector, 37 on FAT16, which then differs from its backup copy), and updates the free-space
# count only when the drive is unmounted. Checking a mounted drive always reports these.
# They are not damage, so they are left out. Anything else is reported.
_FSCK_NOISE = re.compile(r'^\s*$|^fsck|^exfatprogs|^Checking|^Reading|^Starting|^/dev/|'
                         r'^\S+: \d+ files?, \d+/\d+ clusters$|'  # the closing summary line
                         r'^Leaving|dirty bit|not properly unmounted|data may be corrupt|^\s*\d+\) |'
                         r'free cluster summary|auto-correcting|^\s*\*\*\*', re.I)
_BOOT_DIFF = re.compile(r'^\s*(\d+):([0-9a-f]{2})/([0-9a-f]{2})\s*$', re.I)


def fsck_issues(lines):
    """The lines of a Linux disk check that point at real problems."""
    out, k = [], 0
    while k < len(lines):
        line = lines[k]
        if 'differences between boot sector and its backup' in line:
            j, diffs = k + 1, []
            while j < len(lines) and not _BOOT_DIFF.match(lines[j]) and j < k + 4:
                j += 1
            while j < len(lines) and _BOOT_DIFF.match(lines[j]):
                diffs.append(int(_BOOT_DIFF.match(lines[j]).group(1)))
                j += 1
            if diffs and set(diffs) <= {37, 65}:  # only the 'in use' mark
                k = j
                while k < len(lines) and 'Not automatically fixing' in lines[k]:
                    k += 1
                continue
        if not _FSCK_NOISE.search(line):
            out.append(line.strip())
        k += 1
    return out[-20:]


def _health_other(folder, mnt, dev, fs, repair, label):
    cmd, by_hand, fix_by_hand, why = _check_cmd(mnt, dev, fs)
    if repair:  # never repair automatically here: show the command instead
        return Health('unavailable', text=fix_by_hand)
    if why:
        warn(f'Skipping the drive check: {why}')
        if by_hand:
            note(f'To check it yourself: {by_hand}')
        return Health('unavailable', text=by_hand)
    sync()
    drive_key, size = _check_key(mnt)
    spin = Spinner(label or 'Checking drive')
    spin.est = _check_times().get(drive_key) or max(5.0, size / 1e12 * 70)
    spin.hint = "don't unplug it"
    kw = {'encoding': 'oem'} if WINDOWS else {}
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            errors='replace', stdin=subprocess.DEVNULL, **kw)
    q = queue.Queue()
    threading.Thread(target=lambda: [q.put(l) for l in proc.stdout] and None, daemon=True).start()
    lines = []
    while True:
        try:
            lines.append(q.get(timeout=0.1).rstrip('\n'))
        except queue.Empty:
            if proc.poll() is not None and q.empty():
                break
        spin.tick()
    text = '\n'.join(lines)
    if proc.returncode == 0:
        _save_check_time(drive_key, time.time() - spin.t0)
        spin.finish(True, 'Drive is healthy')
        return Health('ok', text=text)
    issues = fsck_issues(lines)
    if LINUX and proc.returncode == 1 and not issues:
        _save_check_time(drive_key, time.time() - spin.t0)
        spin.finish(True, 'Drive is healthy')
        return Health('ok', text=text)
    issues = issues or [f'exit code {proc.returncode}']
    if proc.returncode in ((1, 4) if LINUX else (1, 2, 3)):
        _save_check_time(drive_key, time.time() - spin.t0)
        spin.finish(False, f'Found {plural(len(issues), "problem")} on the drive')
        return Health('issues', issues, text + ('\n' + fix_by_hand if fix_by_hand else ''))
    spin.finish(False, 'Health check reported an error')
    return Health('failed', text=text)


def _inside(path, mnt):
    """Is path the drive at mnt, or inside it? (Any system: C:\\ and /Volumes/X alike.)"""
    if not path:
        return False
    path, mnt = (os.path.normcase(os.path.realpath(p)) for p in (path, mnt))
    return path == mnt or path.startswith(mnt.rstrip(os.sep) + os.sep)


def health_check(folder, repair=False, label=None):
    """Run the system's disk check (or repair, on macOS) with a progress bar."""
    mnt, dev, fs = volume_of(folder)
    if is_internal(mnt):
        return Health('internal')
    if not MAC:
        return _health_other(folder, mnt, dev, fs, repair, label)
    if fs not in ('apfs', 'hfs') and _inside(START_CWD, mnt):  # FAT/exFAT/NTFS are unmounted to be
        # checked, and this Terminal holds the drive (APFS and Mac OS Extended are checked while mounted)
        return Health('busy', ['This Terminal window is inside the drive. Type  cd ~  then start voto-sort again.'],
                      holder='terminal')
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
# Action cameras and drones put their own clock (local time) in the video header, not UTC.
LOCAL_CLOCK_CAMERAS = re.compile(rb'GoPro|DJI|Insta360')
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


# A small built-in EXIF reader, so no extra library is needed on any system.
# It finds the EXIF block in JPEG, HEIC, PNG and TIFF/DNG files and reads the few tags used here.
_TIFF_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}


def _tiff_ifd(d, base, off, e):
    out = {}
    if off <= 0 or base + off + 2 > len(d):
        return out
    n = struct.unpack(e + 'H', d[base + off:base + off + 2])[0]
    for k in range(min(n, 512)):
        p = base + off + 2 + 12 * k
        if p + 12 > len(d):
            break
        tag, typ, cnt = struct.unpack(e + 'HHI', d[p:p + 8])
        size = _TIFF_SIZES.get(typ, 0) * cnt
        if not size or size > 1 << 20:
            continue
        vp = p + 8 if size <= 4 else base + struct.unpack(e + 'I', d[p + 8:p + 12])[0]
        raw = d[vp:vp + size]
        if len(raw) < size:
            continue
        if typ == 2:
            val = raw.split(b'\0')[0].decode('latin-1')
        elif typ == 3:
            val = struct.unpack(e + '%dH' % cnt, raw)
        elif typ in (4, 9):
            val = struct.unpack(e + ('%dI' if typ == 4 else '%di') % cnt, raw)
        elif typ in (5, 10):
            v = struct.unpack(e + ('%dI' if typ == 5 else '%di') % (2 * cnt), raw)
            val = tuple(v[i] / v[i + 1] if v[i + 1] else 0.0 for i in range(0, len(v), 2))
        else:
            val = raw
        out[tag] = val
    return out


def _find_tiff(d):
    """Where the EXIF (TIFF) block starts in the first part of a file, or -1."""
    if d[:4] in (b'II*\x00', b'MM\x00*'):
        return 0
    for marker in (b'Exif\x00\x00', b'eXIf'):
        i = d.find(marker)
        while i >= 0:
            base = i + len(marker) + (4 if marker == b'eXIf' else 0)
            if d[base:base + 4] in (b'II*\x00', b'MM\x00*'):
                return base
            i = d.find(marker, i + 1)
    return -1


def _gps_from(g):
    try:
        if 2 not in g or 4 not in g:
            return None
        dms = lambda v: v[0] + v[1] / 60 + v[2] / 3600
        lat, lon = dms(g[2]), dms(g[4])
        if str(g.get(1, '')).upper().startswith('S'):
            lat = -lat
        if str(g.get(3, '')).upper().startswith('W'):
            lon = -lon
        if abs(lat) < 1e-6 and abs(lon) < 1e-6 or abs(lat) > 90 or abs(lon) > 180:
            return None
        return round(lat, 5), round(lon, 5)
    except Exception:
        return None


def builtin_photo_meta(p):
    """(date, source, model, gps, screenshot_hint), or None if nothing was found."""
    try:
        with open(p, 'rb') as f:
            d = f.read(4 << 20)
    except OSError:
        return None
    xmp = ''
    i = d.find(b'<x:xmpmeta')
    if i >= 0:
        xmp = d[i:d.find(b'</x:xmpmeta>', i) + 12].decode('utf8', 'ignore')
    base = _find_tiff(d)
    ifd0 = sub = gps = {}
    if base >= 0:
        e = '<' if d[base:base + 2] == b'II' else '>'
        try:
            ifd0 = _tiff_ifd(d, base, struct.unpack(e + 'I', d[base + 4:base + 8])[0], e)
            sub = _tiff_ifd(d, base, ifd0[0x8769][0], e) if 0x8769 in ifd0 else {}
            gps = _tiff_ifd(d, base, ifd0[0x8825][0], e) if 0x8825 in ifd0 else {}
        except (struct.error, IndexError, TypeError):
            pass
    if not ifd0 and not xmp:
        return None
    comment = sub.get(0x9286, b'')
    shot = b'Screenshot' in (comment if isinstance(comment, bytes) else b'') or 'Screenshot' in xmp
    model = str(ifd0.get(272, '')).strip('\x00 ')
    date, src = None, 'none'
    for tag, name in ((36867, 'exif:DateTimeOriginal'), (36868, 'exif:DateTimeDigitized')):
        if isinstance(sub.get(tag), str) and parse_local(sub[tag]):
            date, src = parse_local(sub[tag]), name
            break
    if date is None and isinstance(ifd0.get(306), str) and parse_local(ifd0[306]):
        date, src = parse_local(ifd0[306]), 'exif:DateTime'
    if date is None and xmp:
        m = re.search(r'DateCreated[>="]+([0-9T:\-]+)', xmp)
        if m and parse_local(m.group(1)):
            date, src = parse_local(m.group(1)), 'xmp:DateCreated'
    return date, src, model, _gps_from(gps), shot


def photo_meta(p):
    """(date, source, model, gps, screenshot_hint). Pillow first if installed, then the built-in
    reader, then (macOS) sips. Each date field is tried in turn until one makes sense."""
    pil = None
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
                xmp_m = re.search(r'DateCreated[>="]+([0-9T:\-]+)', xmp) if xmp else None
                for value, name in ((sub.get(36867), 'exif:DateTimeOriginal'),
                                    (sub.get(36868), 'exif:DateTimeDigitized'),
                                    (ex.get(306), 'exif:DateTime'),
                                    (xmp_m and xmp_m.group(1), 'xmp:DateCreated')):
                    if value and parse_local(str(value)):
                        d, src = parse_local(str(value)), name
                        break
                pil = (d, src, model, gps, shot)
        except Exception:
            pass  # e.g. HEIC without a plugin
    if pil and pil[0]:
        return pil
    found = builtin_photo_meta(p)
    if found and found[0]:
        return found
    found = found or pil
    if MAC:  # last try: ask macOS
        try:
            out = subprocess.run(['sips', '-g', 'creation', p], capture_output=True, text=True, timeout=30).stdout
            m = re.search(r'creation:\s*(.+)', out)
            if m and parse_local(m.group(1)):  # keep what was already read: camera, place, screenshot
                _, _, model, gps, shot = found or (None, '', '', None, False)
                return parse_local(m.group(1)), 'sips:creation', model, gps, shot
        except Exception:
            pass
    return found or (None, 'none', '', None, False)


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
                    t = QT_EPOCH + dt.timedelta(seconds=secs)
                    if LOCAL_CLOCK_CAMERAS.search(data):  # these write the camera's own clock here
                        return t, 'qt:mvhd(camera clock)', '', gps
                    # phones write UTC here: shown in this computer's time zone
                    return dt.datetime.fromtimestamp(calendar.timegm(t.timetuple())), 'qt:mvhd(utc->local)', '', gps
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
    with open(run_paths(run)['meta'], encoding='utf-8') as f:
        return json.load(f)


def save_meta(run, meta):
    save_json(run_paths(run)['meta'], meta)


def load_run(run):
    run = os.path.abspath(os.path.expanduser(run))
    p = run_paths(run)
    if not os.path.exists(p['meta']):
        raise Problem(f'{run} is not a voto-sort run folder.')
    plan = read_csv(p['plan']) if os.path.exists(p['plan']) else []
    return run, p, load_meta(run), plan


def read_csv(path):
    with open(path, newline='', encoding='utf-8', errors=FS_ERRORS) as fh:
        return list(csv.DictReader(fh))


def write_csv(path, fields, rows):
    with open(path + '.tmp', 'w', newline='', encoding='utf-8', errors=FS_ERRORS) as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(path + '.tmp', path)


def journal_state(path):
    """Replay the log -> {id: 'moved' | 'start' | 'undo-start' | 'home' | 'skipped'}."""
    state = {}
    if not os.path.exists(path):
        return state
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            parts = line.rstrip('\n').split(' ', 2)
            if len(parts) < 2:
                continue
            ev, i = parts[0], parts[1]
            state[i] = {'START': 'start', 'DONE': 'moved', 'UNDO-START': 'undo-start',
                        'UNDO-DONE': 'home', 'SKIP': 'skipped'}.get(ev, state.get(i, 'home'))
    return state


def same_file(path, r):
    """Is the planned file at path (right size)? Guards against a different file with the same name."""
    try:
        return os.path.isfile(path) and os.path.getsize(path) == int(r['size'])
    except OSError:
        return False


def reconcile(folder, plan, jpath):
    """Look at the drive to settle what the log cannot know for sure:
    - a move that was cut off halfway (START without DONE),
    - a move logged as done whose rename never reached the drive (the drive is flushed every
      BATCH files, so after an unplug or power cut the last few can be back at their old names)."""
    state = journal_state(jpath)
    byid = {r['id']: r for r in plan}
    listing = {}

    def there(rel):  # one folder listing instead of a lookup per file: fast on big FAT folders
        d, n = os.path.split(rel)
        if d not in listing:
            try:
                listing[d] = set(os.listdir(os.path.join(folder, d)))
            except OSError:
                listing[d] = set()
        return n in listing[d] or os.path.lexists(os.path.join(folder, rel))

    fixes, back_home, forward, lost, both, changed = [], 0, 0, [], [], []
    for i, s in state.items():
        r = byid.get(i)
        if r is None:
            continue
        src, dst = os.path.join(folder, r['src']), os.path.join(folder, r['dst'])
        if s == 'moved':
            if not there(r['dst']) and same_file(src, r):
                fixes.append(f'UNDO-DONE {i} found at its original place')
                back_home += 1
            continue
        if s == 'home':
            if not there(r['src']) and same_file(dst, r):
                fixes.append(f'DONE {i} found at its new place')
                forward += 1
            continue
        if s == 'skipped':  # left out on purpose: see apply_moves
            continue
        se, de = os.path.lexists(src), os.path.lexists(dst)
        if de and not se and same_file(dst, r):
            fixes.append(f'DONE {i} recovered')
        elif se and not de and same_file(src, r):
            fixes.append(f'UNDO-DONE {i} recovered')
        elif not se and not de:  # cut off mid-rename and the drive lost the entry: report, don't block
            fixes.append(f'DONE {i} lost: under neither name')
            lost.append(r['src'])
        elif se and de:  # both names there: leave both, never overwrite
            fixes.append(f'DONE {i} both names there')
            both.append(r['src'])
        elif se:  # only the old name, but the file changed size (edited?): the rename never happened
            fixes.append(f'UNDO-DONE {i} recovered, changed since the scan')
            changed.append(r['src'])
        else:  # only the new name, changed size: it was moved, then changed
            fixes.append(f'DONE {i} recovered, changed since the scan')
            changed.append(r['dst'])
    if fixes:
        with open_journal(jpath) as fh:
            for line in fixes:
                fsync_append(fh, line)
    if back_home or forward:
        note(f'{plural(back_home + forward, "move")} had not reached the drive before it was unplugged '
             f'(or the {COMPUTER} stopped). Those files are taken as they are on the drive now.')
    if lost:
        warn(f'{plural(len(lost), "file")} {verb(len(lost), "was", "were")} being moved when the drive went away and '
             f'{verb(len(lost), "is", "are")} under '
             'neither name now. A drive check can often find them again:')
        for n in lost[:8]:
            note('· ' + n)
    if both:
        warn(f'{plural(len(both), "file")} {verb(len(both), "is", "are")} on the drive under both the old and the new name. '
             'Both are left as they are:')
        for n in both[:8]:
            note('· ' + n)
    if changed:
        warn(f'{plural(len(changed), "file")} changed size since the scan (edited?). '
             f'Taken as {verb(len(changed), "it is", "they are")}:')
        for n in changed[:8]:
            note('· ' + n)
    return journal_state(jpath)


# Apps that keep their own record of where each photo is. Moving files inside breaks them.
LIBRARIES = {'.photoslibrary': 'Photos library', '.photolibrary': 'iPhoto library',
             '.migratedphotolibrary': 'iPhoto library', '.aplibrary': 'Aperture library',
             '.lrlibrary': 'Lightroom library', '.lrdata': 'Lightroom data folder',
             '.cocatalog': 'Capture One catalog', '.cocatalogdb': 'Capture One catalog'}


def refuse_libraries(folder):
    """Stop if the folder is (inside) an app's photo library. Nothing is touched."""
    path = os.path.realpath(folder)
    for part in path.replace('\\', '/').split('/'):
        for ext, what in LIBRARIES.items():
            if part.lower().endswith(ext):
                raise Problem(f'this folder is inside a {what} ({part}). Moving files there would break it. '
                              f'Export the photos to a normal folder and sort that.')


def has_side_copy(folder, run):
    """Does the folder hold this run's own copy (.voto-sort/RUN)? Only the drive it ran on has it."""
    return any(os.path.isdir(os.path.join(folder, s, os.path.basename(run))) for s in (SIDE,) + OLD_SIDES)


def find_folder(run, meta):
    """The run's folder on its own drive, wherever that drive is mounted now ('' if not plugged in).
    A drive can come back under another name (/Volumes/NO NAME 1) or another letter (F: instead of E:)."""
    want = meta.get('drive_id', '')
    rel = os.path.relpath(meta['folder'], meta['mountpoint'])
    for mnt in [meta['mountpoint']] + [m for m in mountpoints() if m != meta['mountpoint']]:
        cand = os.path.normpath(os.path.join(mnt, rel))
        if not os.path.isdir(cand) or volume_of(cand)[0] != mnt:
            continue
        if want:
            got = drive_id(mnt)
            if got == want or (not got and has_side_copy(cand, run)):  # '' : the system did not say
                return cand
        elif mnt == meta['mountpoint'] or has_side_copy(cand, run):  # runs from before 2.1 kept no id
            return cand
    return ''


def check_folder_ready(run, meta):
    """The folder to work on. Follows the drive if it is mounted somewhere else now, and refuses
    a different drive that happens to have the same name and folders (camera cards often do)."""
    folder = find_folder(run, meta)
    if not folder:
        if os.path.isdir(meta['folder']) and volume_of(meta['folder'])[0] == meta['mountpoint']:
            raise Problem(f'the drive at {meta["mountpoint"]} is not the one this run was made on, '
                          f'even if it has the same name. Nothing was changed. Plug in the right drive.')
        raise Problem(f'{meta["folder"]} is not there. Is the drive plugged in?')
    refuse_libraries(folder)
    if folder != meta['folder']:
        note(f'The drive is now at {volume_of(folder)[0]}: continuing there.')
        meta.update(folder=folder, mountpoint=volume_of(folder)[0])
        save_meta(run, meta)
    return folder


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


def readable_runs():
    """[(run, meta, plan, moved)], oldest first. A damaged run folder is left out, not a crash."""
    out = []
    for r in all_runs():
        try:
            out.append((r,) + run_progress(r))
        except Exception:
            pass
    return out


def run_progress(run):
    """(meta, plan, moved). Files left out of the sort are not in plan. A move that was cut off
    counts as moved: there is something to settle (the next command does, see reconcile)."""
    _, p, meta, plan = load_run(run)
    state = journal_state(p['journal'])
    plan = [r for r in plan if state.get(r['id']) != 'skipped']
    moved = sum(1 for r in plan if state.get(r['id']) in ('moved', 'start', 'undo-start'))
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


def file_sizes(folder, names):
    """{name: size} of the files that are still there."""
    sizes = {}
    for n in names:
        try:
            sizes[n] = os.path.getsize(os.path.join(folder, n))
        except OSError:
            pass
    return sizes


# Folders a merge never goes into: apps keep their own record of what is inside (moving a file
# breaks them), and recycle bins hold what someone deleted.
BUNDLES = set(LIBRARIES) | {'.app', '.bundle', '.framework', '.plugin', '.pkg', '.imovielibrary',
                            '.fcpbundle', '.tvlibrary', '.musiclibrary', '.photosmigrationlibrary',
                            '.theater', '.rcproject', '.dvdmedia', '.band'}
SYSTEM_DIRS = {'$recycle.bin', 'recycler', 'system volume information', 'lost+found', 'found.000'}


def left_alone(d, name):
    """Is the folder name (inside d) one a merge must not go into?"""
    low = name.lower()
    return (name.startswith('.') or name in OLD_SIDES or low in SYSTEM_DIRS
            or os.path.splitext(low)[1] in BUNDLES or os.path.islink(os.path.join(d, name))
            or os.path.isfile(os.path.join(d, name, 'Contents', 'Info.plist')))  # any other macOS bundle


def walk_media(root, sources, skipped=None):
    """Every photo/video inside the source folders, at any depth, as paths relative to root
    ('iphone5/2019/IMG_1.JPG'). Hidden folders (our own .voto-sort too), app libraries and recycle
    bins are left out; skipped (a list) gets the visible ones of those."""
    media, other = [], []
    for s in sources:
        for d, dirs, files in os.walk(os.path.join(root, s) if s else root):
            keep = []
            for x in sorted(dirs):
                if not left_alone(d, x):
                    keep.append(x)
                elif skipped is not None and not x.startswith('.') and x not in OLD_SIDES:
                    skipped.append(os.path.relpath(os.path.join(d, x), root).replace(os.sep, '/'))
            dirs[:] = keep
            for n in sorted(files):
                p = os.path.join(d, n)
                if n.startswith('.') or os.path.islink(p) or not os.path.isfile(p):
                    continue
                rel = os.path.relpath(p, root).replace(os.sep, '/')
                (media if os.path.splitext(n)[1].lower() in PHOTO_EXT | VIDEO_EXT else other).append(rel)
    return media, other


def _same_path(a, b):
    """The same folder? Also when spelled in another case on a drive that ignores case (FAT, macOS)."""
    if os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b)):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:  # one of them is not there (yet)
        return False


def default_target(sources):
    """One folder: itself. Several: a new folder Photos next to them (Photos 2, ... if that is taken)."""
    if len(sources) == 1:
        return sources[0]
    base = os.path.commonpath(sources)
    for name in ['Photos'] + [f'Photos {k}' for k in range(2, 100)]:
        cand = os.path.join(base, name)
        if not os.path.lexists(cand) or (os.path.isdir(cand) and only_junk(cand)):
            return cand
    raise Problem(f'pick a folder to merge into (--into): {base} has Photos 2 to 99 already.')


def merge_setup(folders, into=None):
    """Check a merge before anything is read. Returns {'root', 'sources', 'into'}: root holds them
    all (the run works there); sources and into are relative to it, with / ('' is root itself)."""
    srcs = []
    for f in folders:
        f = os.path.normpath(os.path.abspath(os.path.expanduser(f)))
        if not os.path.isdir(f):
            raise Problem(f'{f} is not a folder.')
        refuse_libraries(f)
        if not any(_same_path(f, s) for s in srcs):  # named twice is fine
            srcs.append(f)
    if not srcs:
        raise Problem('name the folders to merge.')
    mnt = volume_of(srcs[0])[0]
    for s in srcs:
        if volume_of(s)[0] != mnt:
            raise Problem(f'{s} is on another drive than {srcs[0]}. Merging moves files, '
                          'so the folders must all be on one drive.')
    for a in srcs:
        for b in srcs:
            if a != b and _inside(a, b):
                raise Problem(f'{a} is inside {b}. Name only the outer one: everything inside it is merged too.')
    into = os.path.normpath(os.path.abspath(os.path.expanduser(into or default_target(srcs))))
    same = [s for s in srcs if _same_path(into, s)]
    if same:
        into = same[0]  # spelled as the folder is (Windows: c:\x\photos is C:\X\Photos)
    else:
        for s in srcs:
            if _inside(into, s):
                raise Problem(f'{into} is inside {s}, which is being merged. '
                              'Pick a new folder next to them, or one of them.')
        if os.path.lexists(into):
            if not os.path.isdir(into):
                raise Problem(f'{into} is a file, not a folder.')
            if not only_junk(into):
                raise Problem(f'{os.path.basename(into)} already has files in it. Add it to the folders '
                              'to merge, or pick a new name.')
        parent = os.path.dirname(into)
        if not os.path.isdir(parent):
            raise Problem(f'{parent} is not there.')
        if volume_of(parent)[0] != mnt:
            raise Problem(f'{into} is on another drive. Merging moves files, so it has to be on the same '
                          'drive as the folders.')
    root = os.path.commonpath(srcs + [into])
    rel = lambda x: '' if _same_path(x, root) else os.path.relpath(x, root).replace(os.sep, '/')
    return {'root': root, 'sources': [rel(s) for s in srcs], 'into': rel(into)}


def scan(folder, health=None, merge=None):
    """Read every photo/video once: fingerprint + date + kind + camera + location. Read-only.
    merge: {'sources', 'into'} from merge_setup; then folder is its root and subfolders are read too."""
    folder = os.path.abspath(folder)
    refuse_libraries(folder)
    mnt, dev, fs = volume_of(folder)
    if merge:
        subdirs = []  # here: the folders left out (libraries, recycle bins)
        media, other = walk_media(folder, merge['sources'], subdirs)
        if not media:
            raise Problem('there are no photos or videos in these folders.')
    else:
        media, other, subdirs = list_media(folder)
        if not media:
            raise Problem('there are no photos or videos directly in this folder.')
    sizes = file_sizes(folder, media)
    media = [n for n in media if n in sizes]  # a file deleted meanwhile is simply not there
    total = sum(sizes.values())
    bar = Bar('Reading files', total, unit='bytes')
    rows, done = [], 0
    for n in media:
        p = os.path.join(folder, n)
        base = n.rsplit('/', 1)[-1]
        ext = os.path.splitext(base)[1].lower()
        row = {'name': n, 'size': sizes[n], 'error': ''}
        try:
            s = os.stat(p)
            h = hashlib.sha256()
            with open(p, 'rb') as f:
                for chunk in iter(lambda: f.read(4 << 20), b''):
                    h.update(chunk)
                    done += len(chunk)
                    bar.update(done, base)
            d, src, kind, model, gps = file_meta(p, base, ext)
            row.update(sha256=h.hexdigest(), date=d.isoformat(sep=' ') if d else '', source=src,
                       kind=kind, model=model, lat=gps[0] if gps else '', lon=gps[1] if gps else '',
                       orig_mtime=s.st_mtime, orig_crtime=created_time(s))
        except OSError as e:
            row.update(error=f'{e.strerror or e}')
        rows.append(row)
        bar.update(done, n)
    bar.finish(f'{human(total)}, {plural(len(media), "file")}')

    os.makedirs(RUNS_HOME, exist_ok=True)
    stamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S')
    label = 'merge-' + os.path.basename(os.path.normpath(os.path.join(folder, merge['into']))) if merge else os.path.basename(folder)
    base = os.path.join(RUNS_HOME, f'{re.sub(r"[^A-Za-z0-9_-]+", "_", label)}-{stamp}')
    run, k = base, 2
    while True:  # two scans of same-named folders in the same second
        try:
            os.makedirs(run)
            break
        except FileExistsError:
            run, k = f'{base}-{k}', k + 1
    p = run_paths(run)
    write_csv(p['scan'], SCAN_FIELDS, rows)
    meta = {'tool': f'voto-sort {VERSION}', 'folder': folder, 'mountpoint': mnt, 'fstype': fs,
            'device': dev, 'drive_id': '' if is_internal(mnt) else drive_id(mnt),  # own disk: its id
            # changes with every macOS update (it names the system snapshot), and it cannot be swapped anyway
            'created': time.time(), 'health': health or 'skipped',
            'other_files': other, 'subfolders': subdirs}
    if merge:
        meta['merge'] = {'sources': merge['sources'], 'into': merge['into']}
    save_meta(run, meta)
    return run


def load_scan(run):
    rows = read_csv(run_paths(run)['scan'])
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
        warn(f'{plural(len(s["unreadable"]), "file")} could not be read and will stay where {verb(len(s["unreadable"]), "it is", "they are")}:')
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
    cache = load_json(path, {})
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
                save_json(path, cache)
            bar.update(i, c)
        else:
            bar.finish(f'{plural(len(todo), "place")} looked up')
        save_json(path, cache)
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
    return math.ceil(len(name.encode('utf-16-le', 'surrogatepass')) / 2 / 13) + 1


def new_name(r, names):
    n = r['name'].rsplit('/', 1)[-1]  # a merge reads subfolders: the name is the last part
    d = r['dt']
    if not d or names == 'keep' or DATE_PREFIX.match(n):
        return n
    if names == 'compact':
        return f'{d:%Y%m%d_%H%M%S}_{n}'
    return f'{d:%Y-%m-%d %H%M%S} {n}'


def merge_into(meta):
    """The folder a merge sorts into, relative to the run's folder ('' when not a merge)."""
    return (meta.get('merge') or {}).get('into', '')


def inner(dst, into):
    """A planned path without the merge folder in front: the layout the person sees."""
    return dst[len(into) + 1:] if into and dst.startswith(into + '/') else dst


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
    folder = check_folder_ready(run, meta)  # the plan looks at what is already on the drive
    rows = [r for r in load_scan(run) if not r['error']]
    places = places or {}

    # exact duplicates: keep the first, set the others aside. A copy that an earlier sort already put
    # in a Duplicates folder is the one to set aside again; in a merge into one of the folders, a copy
    # that is already in it is the one to keep.
    into = merge_into(meta)
    outside = lambda r: bool(into) and not r['name'].startswith(into + '/')
    first = {}
    for r in sorted(rows, key=lambda r: (r['dt'] is None, f'/{DUPES}/' in '/' + r['name'], outside(r), r['name'])):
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

    join = lambda *parts: '/'.join(x for x in parts if x)
    taken, plan = set(), []
    for r in rows:
        sub = join(into, folder_of(r))
        base = new_name(r, names)
        if join(sub, base) == r['name']:
            continue  # nothing would change for this file
        stem, ext = os.path.splitext(base)
        cand, k = base, 2
        key = lambda c: join(sub, c).lower()
        while key(cand) in taken or (os.path.lexists(os.path.join(folder, sub, cand))
                                     and join(sub, cand) != r['name']):
            cand, k = f'{stem} ({k}){ext}', k + 1
        if len(cand) > 255:
            raise Problem(f'new name too long for the drive: {cand}')
        taken.add(key(cand))
        plan.append({'src': r['name'], 'dst': join(sub, cand), 'size': r['size'],
                     'sha256': r['sha256'], 'date': r['date'], 'source': r['source'],
                     'orig_mtime': r['orig_mtime'], 'orig_crtime': r['orig_crtime']})
    plan.sort(key=lambda r: r['dst'].lower())
    for i, r in enumerate(plan, 1):
        r['id'] = str(i)

    # FAT32: one folder can hold only ~65k entries; refuse to fill one past 80 %
    per = collections.Counter()
    for r in plan:
        sub = os.path.dirname(r['dst'])
        per[sub] += fat_entries(os.path.basename(r['dst'])) + (fat_entries('._' + os.path.basename(r['dst'])) if MAC else 0)
    if meta['fstype'] == 'msdos':  # what is already in those folders counts too
        moving = {r['src'] for r in plan}
        for sub in list(per):
            try:
                there = os.listdir(os.path.join(folder, sub))
            except OSError:
                continue  # a new folder
            per[sub] += sum(fat_entries(n) for n in there
                            if not (sub == '' and (n in moving or n[2:] in moving)))  # ._ goes along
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


def show_preview(plan, folder, into=''):
    section('The new layout')
    tops = collections.OrderedDict()
    for r in plan:
        parts = inner(r['dst'], into).split('/')
        top = parts[0] if len(parts) > 1 else '(renamed in place)'
        t = tops.setdefault(top, [0, set()])
        t[0] += 1
        if len(parts) > 2:
            t[1].add(parts[1])
    say(f'    {st(os.path.basename(os.path.normpath(os.path.join(folder, into))) + "/", WHITE, bold=True)}')
    items = list(tops.items())
    shown = items if len(items) <= 16 else items[:7] + [('…', None)] + items[-7:]
    for k, (name, t) in enumerate(shown):
        last = k == len(shown) - 1
        branch = st('└─ ' if last else '├─ ', TRACK)
        if t is None:
            say(f'    {branch}{st("…", DARK)}')
            continue
        sub = f'  in {plural(len(t[1]), "folder")}' if t[1] else ''
        shown_name = name if name.startswith('(') else name + '/'
        say(f'    {branch}{st(shown_name, MINT)}'
            f'{" " * max(1, 19 - len(shown_name))}{st(f"{t[0]:,}", WHITE)}{st(sub, GREY)}')
    rel = [inner(r['dst'], into) for r in plan]
    subs = sorted({'/'.join(d.split('/')[:2]) for d in rel if d.count('/') >= 2
                   and d.split('/')[0] not in (SHOTS, VIDS, DUPES)})
    if subs:
        step = max(len(subs) // 4, 1)
        for s in subs[::step][:4]:
            note('· ' + s + '/')
        if len(subs) > 4:
            note(f'· … {plural(len(subs), "folder")} in all')
    say()
    picks = plan[:: max(len(plan) // 3, 1)][:3]
    for r in picks:
        src = r['src']
        if len(src) > 38 and '/' in src:  # a merge: which folder, and the name
            src = f'{src.split("/")[0]}/…/{src.rsplit("/", 1)[-1]}'
        src = src if len(src) <= 38 else src[:37] + '…'
        say(f'    {st(src, GREY)}  {st("→", ACCENT, bold=True)}  {st(inner(r["dst"], into), WHITE)}')


# =============================================================== the moving parts

class _Stop:
    requested = False


def _on_sigint(signum, frame):
    _Stop.requested = True


def _stopped_because(folder, what, moved):
    if not os.path.isdir(folder):
        what = 'the drive is gone (unplugged?)'
    return (f'{what}. Stopped.\n  {moved:,} files were moved before this, all logged. '
            f'Run voto-sort again to continue, or undo.')


def apply_moves(run, only=None, label='Sorting'):
    """Move files as planned. Journaled before+after every move, resumable, never overwrites."""
    run, p, meta, plan = load_run(run)
    folder = check_folder_ready(run, meta)
    if meta.get('refuse'):
        raise Problem(f'folders {", ".join(meta["refuse"])} would be too full for this drive. Plan again by month.')
    keep_awake()
    into = merge_into(meta)
    in_only = lambda r: inner(r['dst'], into).split('/')[0] == only and '/' in inner(r['dst'], into)
    if only and not any(in_only(r) for r in plan):
        raise Problem(f'the plan has no folder called {only}. Nothing was changed.')
    state = reconcile(folder, plan, p['journal'])
    todo = [r for r in plan if state.get(r['id'], 'home') == 'home' and (not only or in_only(r))]
    if not todo:
        return 0, sum(1 for r in plan if state.get(r['id']) not in ('moved', 'skipped'))
    if not os.access(folder, os.W_OK):
        raise Problem(f'{folder} cannot be written to. Is the drive locked (the switch on the side '
                      'of an SD card) or full? Nothing was changed.')

    # Before the first move a problem means "scan again". Once files were moved, one file that is
    # gone or changed must not block the rest: it is left out, logged and reported.
    resuming = any(s != 'home' for s in state.values())
    spin = Spinner('Double-checking every file before moving')
    skip = []
    for k, r in enumerate(todo):
        src, dst = os.path.join(folder, r['src']), os.path.join(folder, r['dst'])
        why = ''
        if not os.path.isfile(src):
            why = f'{r["src"]} is gone since the scan'
        elif os.path.getsize(src) != int(r['size']):
            why = f'{r["src"]} changed since the scan'
        elif os.path.lexists(dst):
            why = f'{r["dst"]} already exists'
        if why and not resuming:
            spin.finish(False, 'Stopped before moving anything')
            raise Problem(f'{why}. Nothing was changed. Scan again.')
        if why:
            skip.append((r, why))
        if k % 200 == 0:
            spin.tick(f'{k:,}/{len(todo):,}')
    spin.finish(None, '')  # all fine: nothing to say
    if skip:
        with open_journal(p['journal']) as j:
            for r, why in skip:
                fsync_append(j, f'SKIP {r["id"]} {why}')
        warn(f'{plural(len(skip), "file")} left out ({verb(len(skip), "it", "they")} changed since the sort started):')
        for r, why in skip[:8]:
            note('· ' + why)
        left_out = {id(r) for r, _ in skip}
        todo = [r for r in todo if id(r) not in left_out]
        if not todo:
            return 0, 0

    for sub in {os.path.dirname(r['dst']) for r in todo}:  # a file where a folder has to go
        d = sub
        while d:
            if os.path.lexists(os.path.join(folder, d)) and not os.path.isdir(os.path.join(folder, d)):
                raise Problem(f'there is a file called {d}, so the folder {d}/ cannot be made. '
                              'Rename that file and run voto-sort again. Nothing was changed.')
            d = os.path.dirname(d)

    # Note which folders this run makes, before making them: undo removes only those.
    # (Runs from before 2.1 that already moved files did not note them; undo then falls back.)
    subs = sorted({os.path.dirname(r['dst']) for r in todo if os.path.dirname(r['dst'])})
    if 'made_dirs' in meta or all(s == 'home' for s in state.values()):
        made = set(meta.get('made_dirs') or [])
        for sub in subs:
            d = sub
            while d:
                if not os.path.isdir(os.path.join(folder, d)):
                    made.add(d)
                d = os.path.dirname(d)
        meta['made_dirs'] = sorted(made)
        save_meta(run, meta)
    # sorting (again): an earlier undo, dates and check no longer cover every file
    if [meta.pop(k) for k in ('undone', 'undo_kept', 'dates_done', 'verified', 'tidied') if k in meta]:
        save_meta(run, meta)
    mark_merged(run, meta, folder)  # a merge: earlier runs on those folders cannot be undone on their own now
    side = os.path.join(folder, SIDE, os.path.basename(run))
    os.makedirs(side, exist_ok=True)
    hide(os.path.join(folder, SIDE))
    for k in ('plan', 'meta', 'report'):
        if os.path.exists(p[k]):
            shutil.copy2(p[k], side)
    for sub in subs:
        os.makedirs(os.path.join(folder, sub), exist_ok=True)
    sync()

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
                    sync()
                    raise Problem(_stopped_because(folder, f'moving {r["src"]} failed: {e}', moved))
                if os.path.lexists(src) or not same_file(dst, r):
                    sync()
                    raise Problem(_stopped_because(folder, f'after moving {r["src"]} the result does not '
                                                           'look right', moved))
                fsync_append(j, f'DONE {r["id"]}')
                moved += 1
                if moved % BATCH == 0:
                    sync()
                bar.update(moved, r['dst'])
    finally:
        signal.signal(signal.SIGINT, old)
        sync()
        try:
            if os.path.exists(p['journal']):
                shutil.copy2(p['journal'], side)
                sync()
        except OSError:
            pass  # the drive is gone: the log on this computer is the one that counts
    if _Stop.requested:
        bar.finish(f'paused after {moved:,}')
        raise Problem(f'paused safely after {moved:,} moves. Run voto-sort again to continue.')
    bar.finish(f'{moved:,} moved')
    final = journal_state(p['journal'])
    return moved, sum(1 for r in plan if final.get(r['id']) not in ('moved', 'skipped'))


def set_dates(run):
    run, p, meta, plan = load_run(run)
    folder = check_folder_ready(run, meta)
    keep_awake()
    state = reconcile(folder, plan, p['journal'])
    todo = [r for r in plan if r['date'] and state.get(r['id']) == 'moved']
    bar = Bar('Setting dates', len(todo))
    missed = []
    for n, r in enumerate(todo, 1):
        ts = time.mktime(dt.datetime.fromisoformat(r['date']).timetuple())
        path = os.path.join(folder, r['dst'])
        try:
            set_times(path, ts, ts)
        except OSError as e:
            if not os.path.isdir(folder):
                raise Problem('the drive is gone (unplugged?). Plug it back in and run voto-sort again.')
            why = 'not where the sort put it' if not os.path.lexists(path) else e.strerror or str(e)
            missed.append(f'{r["dst"]}  ({why})')
        if n % BATCH == 0:
            sync()
        bar.update(n, r['dst'])
    sync()
    bar.finish(f'{len(todo) - len(missed):,} files dated')
    if missed:
        warn(f'{plural(len(missed), "file")} could not be dated:')
        for m in missed[:8]:
            note('· ' + m)
    meta['dates_done'] = time.time()
    save_meta(run, meta)
    return len(todo)


def verify(run, health=True):
    run, p, meta, plan = load_run(run)
    folder = check_folder_ready(run, meta)
    keep_awake()
    state = reconcile(folder, plan, p['journal'])
    skipped = [r for r in plan if state.get(r['id']) == 'skipped']  # changed by someone else: not ours to check
    plan = [r for r in plan if state.get(r['id']) != 'skipped']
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
    waiting = sum(1 for r in plan if state.get(r['id']) != 'moved')
    if waiting and waiting < len(plan):
        note(f'{plural(waiting, "file")} not sorted yet (still at the old name). '
             f'To finish: voto-sort apply "{run}"')
    if skipped:
        note(f'{plural(len(skipped), "file")} left out of the sort because {verb(len(skipped), "it", "they")} '
             'changed after it started: not checked.')
    h = health_check(folder) if health else Health('skipped')
    meta['health_after'] = h.status
    if not bad_files:  # every file is identical; the drive check result is kept on its own
        meta['verified'] = time.time()
    save_meta(run, meta)
    return bad_files, h


def remove_tree(path):
    """Delete a folder. On FAT drives macOS removes each file's ._ companion by itself,
    so a file that is already gone is fine."""
    def gone_ok(func, p, exc):
        exc = exc if isinstance(exc, BaseException) else exc[1]
        if not isinstance(exc, FileNotFoundError):
            raise exc
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=gone_ok)
    else:
        shutil.rmtree(path, onerror=gone_ok)


def emptied(d):
    """Nothing left in d but system junk (.DS_Store, ._ files) and voto-sort's own notes (.voto-sort)."""
    try:
        names = os.listdir(d)
    except OSError:
        return False
    for x in names:
        p = os.path.join(d, x)
        if os.path.islink(p):
            return False
        if os.path.isdir(p):
            if x not in (SIDE,) + OLD_SIDES:
                return False
        elif not (x in JUNK or x.startswith('._')):
            return False
    return True


def what_is_left(top):
    """The first thing a person would see in a folder that stays ('notes.txt', 'To print/')."""
    for d, dirs, files in os.walk(top):
        dirs[:] = sorted(x for x in dirs if x not in (SIDE,) + OLD_SIDES)
        rel = lambda n: os.path.relpath(os.path.join(d, n), top).replace(os.sep, '/')
        left = sorted(n for n in files if n not in JUNK and not n.startswith('._'))
        if left:
            return rel(left[0])
        if dirs and not any(os.listdir(os.path.join(d, x)) for x in dirs):
            return rel(dirs[0]) + '/'
    return ''


def tidy_merge(run):
    """After a merge has moved everything: remove the folders it emptied, that is the folders files
    were moved out of and the folders around them, up to each merged folder. Nothing else: a folder
    that was empty before, or still holds anything (a text file, a hidden file) stays. voto-sort's
    own notes in them are moved into this run's notes, so undo can put them back.
    Returns (removed, kept): merged folders removed, and the ones that stay with what is in each."""
    run, p, meta, plan = load_run(run)
    m = meta.get('merge')
    if not m:
        return [], []
    state = journal_state(p['journal'])
    if any(state.get(r['id'], 'home') not in ('moved', 'skipped') for r in plan):
        return [], []  # not finished: nothing is removed halfway
    folder = check_folder_ready(run, meta)
    target = os.path.join(folder, m['into'])
    cands = set()
    for r in plan:
        if state.get(r['id']) != 'moved':
            continue
        d = r['src'].rsplit('/', 1)[0] if '/' in r['src'] else ''
        while d and d not in cands:
            cands.add(d)
            if d in m['sources']:
                break
            d = d.rsplit('/', 1)[0] if '/' in d else ''
    tidied, notes = list(meta.get('tidied', [])), meta.setdefault('kept_notes', [])
    for rel in sorted(cands, key=lambda d: d.count('/'), reverse=True):  # deepest first
        d = os.path.join(folder, rel)
        if not os.path.isdir(d) or _inside(target, d) or not emptied(d):
            continue
        try:
            for x in sorted(os.listdir(d)):
                if x in (SIDE,) + OLD_SIDES and os.path.isdir(os.path.join(d, x)):
                    k = len(notes) + 1
                    while os.path.lexists(os.path.join(folder, SIDE, os.path.basename(run), 'kept', str(k))):
                        k += 1  # a copy left by a run that stopped halfway
                    keep = os.path.join(SIDE, os.path.basename(run), 'kept', str(k))
                    copy_notes(os.path.join(d, x), os.path.join(folder, keep))
                    notes.append([f'{rel}/{x}', keep.replace(os.sep, '/')])
                    save_meta(run, meta)  # noted at once: undo must find them even after a crash
                    remove_tree(os.path.join(d, x))
            for x in os.listdir(d):  # only junk is left (checked above): one by one, never a whole tree
                try:
                    os.remove(os.path.join(d, x))
                except FileNotFoundError:
                    pass  # FAT on macOS: a ._ file goes with its file
            os.rmdir(d)  # fails if anything appeared meanwhile: then it simply stays
        except OSError:
            continue
        tidied.append(rel)
    sync()
    removed = [s for s in m['sources'] if s in tidied]
    kept = [(s, what_is_left(os.path.join(folder, s))) for s in m['sources']
            if os.path.isdir(os.path.join(folder, s)) and not _inside(target, os.path.join(folder, s))]
    meta['tidied'] = sorted(set(tidied))
    save_meta(run, meta)
    return removed, kept


def copy_notes(src, dst):
    """Copy a notes folder (.voto-sort: a few small files). Copied, never moved: macOS does not update
    a FAT folder's link to its parent when the folder moves, and the drive check then reports it."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copytree(src, dst)
    for d, dirs, files in os.walk(src):
        for n in files:
            a = os.path.join(d, n)
            b = os.path.join(dst, os.path.relpath(a, src))
            if not os.path.isfile(b) or os.path.getsize(b) != os.path.getsize(a):
                raise OSError(f'copying {a} did not work')


def untidy(run, meta, folder):
    """Undo of a merge: bring back the folders it removed and voto-sort's notes that were in them.
    Returns what could not be brought back."""
    failed = []
    for rel in sorted(meta.get('tidied', []), key=lambda d: d.count('/')):
        try:
            os.makedirs(os.path.join(folder, rel), exist_ok=True)
        except OSError as e:
            failed.append(f'{rel}/  ({e.strerror or e})')
    for orig, keep in meta.get('kept_notes', []):
        src, dst = os.path.join(folder, keep), os.path.join(folder, orig)
        if not os.path.exists(src):
            continue  # already back
        try:
            if not os.path.lexists(dst):  # there already: a copy-back that was cut off before cleaning up
                copy_notes(src, dst)
            remove_tree(src)
        except OSError as e:
            failed.append(f'{orig}  ({e.strerror or e})')
    return failed


def mark_merged(run, meta, folder, on=True):
    """Earlier runs on the merged folders (a sort of one of them, of a folder around one, or an
    earlier merge into one of them): their files were moved on by this merge, so their own undo
    waits until this merge is undone. on=False lifts that again, wherever the drive is now."""
    m = meta.get('merge')
    if not m:
        return
    name = os.path.basename(run)
    srcs = [os.path.normpath(os.path.join(folder, s)) for s in m['sources']]
    mnt = volume_of(folder)[0]
    for other in all_runs():
        if os.path.basename(other) == name:
            continue
        try:
            om = load_meta(other)
            if not on:
                if om.get('merged_into') == name:
                    om.pop('merged_into')
                    save_meta(other, om)
                continue
            if om.get('merged_into'):
                continue  # already waiting for another merge
            area = om['folder']  # where that run put files
            if om.get('merge'):
                area = os.path.normpath(os.path.join(area, om['merge']['into']))
            if meta.get('drive_id') and om.get('drive_id'):  # the same drive, wherever it is mounted now
                if om['drive_id'] != meta['drive_id']:
                    continue
                area = os.path.normpath(os.path.join(mnt, os.path.relpath(area, om['mountpoint'])))
            # (own disk, or a run from before 2.1 that kept no drive id: the paths as they are)
            hit = False
            for s in srcs:
                if _inside(area, s):  # that run worked in a merged folder (or in one inside it)
                    hit = True
                elif _inside(s, area):  # a folder around a merged one: only if it put files in there
                    rows = read_csv(run_paths(other)['plan']) if os.path.exists(run_paths(other)['plan']) else []
                    hit = any(_inside(os.path.join(area, r['dst']), s) for r in rows)
                if hit:
                    break
            if hit:
                om['merged_into'] = name
                save_meta(other, om)
        except (OSError, ValueError, KeyError):
            continue  # a damaged run folder is not this merge's problem


def undo(run):
    """Put every moved file back. A file that is no longer where the sort put it is skipped and
    reported; it never stops the others. Returns the files that could not be put back."""
    run, p, meta, plan = load_run(run)
    if meta.get('merged_into'):
        raise Problem(f'these files were merged into another folder later (run {meta["merged_into"]}). '
                      'Undo that merge first. Nothing was changed.')
    folder = check_folder_ready(run, meta)
    keep_awake()
    # Not a single moved file where this run put it (nor back at its old place)? Then a folder was
    # most likely renamed or moved since. Stop before changing anything: going on would only bring
    # back empty folders. (Some files missing is normal: those are reported, the rest go back.)
    state = journal_state(p['journal'])
    out = [r for r in plan if state.get(r['id']) in ('moved', 'start', 'undo-start')]
    if out and not any(os.path.lexists(os.path.join(folder, r[k])) for r in out for k in ('dst', 'src')):
        where = sorted({r['dst'].split('/')[0] for r in out if '/' in r['dst']})
        where = merge_into(meta) or (', '.join(where[:3]) + (' …' if len(where) > 3 else '')) or 'the folder'
        raise Problem(f'none of the {len(out):,} files of this run are where it put them '
                      f'(in {os.path.join(folder, where)}). Was that folder renamed or moved? '
                      'Give it its old name back, then undo again. Nothing was changed.')
    # From here on, files still sorted are an undo to finish (or files it had to leave), never
    # a sort to continue. Noted first, so it holds even if the drive is unplugged halfway.
    meta['undone'] = time.time()
    meta.pop('undo_kept', None)
    save_meta(run, meta)
    state = reconcile(folder, plan, p['journal'])
    back = [r for r in plan if state.get(r['id']) == 'moved'][::-1]
    bar = Bar('Putting back', len(back))
    n, left, undated = 0, [], 0
    old = signal.signal(signal.SIGINT, signal.SIG_IGN)  # finish undo once started
    try:
        with open_journal(p['journal']) as j:
            for k, r in enumerate(back, 1):
                src, dst = os.path.join(folder, r['src']), os.path.join(folder, r['dst'])
                bar.update(k, r['src'])
                if not os.path.lexists(dst):
                    if not os.path.isdir(folder):
                        raise Problem(f'the drive is gone (unplugged?) after putting back {n:,} files, '
                                      'all logged. Plug it back in and run undo again to continue.')
                    if same_file(src, r):  # already back at its old name
                        fsync_append(j, f'UNDO-DONE {r["id"]} found at its original place')
                        n += 1
                    else:
                        left.append(f'{r["dst"]}  (not there any more)')
                    continue
                if os.path.lexists(src):  # never overwrite
                    left.append(f'{r["dst"]}  (another file is now called {r["src"]})')
                    continue
                try:
                    os.makedirs(os.path.dirname(src), exist_ok=True)  # a merge removed the folders it emptied
                except OSError as e:
                    if not os.path.isdir(folder):
                        raise Problem(f'the drive is gone (unplugged?) after putting back {n:,} files, '
                                      'all logged. Plug it back in and run undo again to continue.')
                    left.append(f'{r["dst"]}  (its old folder cannot be made again: {e.strerror or e})')
                    continue
                fsync_append(j, f'UNDO-START {r["id"]}')
                try:
                    move_no_overwrite(dst, src)
                except Exception as e:
                    fsync_append(j, f'FAIL {r["id"]} undo {e!r}')
                    sync()
                    if not os.path.isdir(folder):
                        raise Problem(f'the drive is gone (unplugged?) after putting back {n:,} files, '
                                      'all logged. Plug it back in and run undo again to continue.')
                    left.append(f'{r["dst"]}  ({e})')
                    continue
                fsync_append(j, f'UNDO-DONE {r["id"]}')
                n += 1
                try:
                    set_times(src, float(r['orig_mtime']), r['orig_crtime'])
                except (OSError, ValueError):
                    undated += 1
                if n % BATCH == 0:
                    sync()
    finally:
        signal.signal(signal.SIGINT, old)
        sync()
    bar.finish(f'{n:,} back where {verb(n, "it was", "they were")}')
    if undated:
        warn(f'{plural(undated, "file")} {verb(undated, "is", "are")} back, but the old dates could not be set.')
    if left:
        warn(f'{plural(len(left), "file")} could not be put back and will stay as {verb(len(left), "it is", "they are")}:')
        for line in left[:10]:
            note('· ' + line)
        if len(left) > 10:
            note(f'· … and {len(left) - 10} more')

    # a merge: the folders it removed and the notes that were in them come back
    notes_left = untidy(run, meta, folder)
    if notes_left:
        warn(f'{plural(len(notes_left), "folder")} the merge removed could not be brought back:')
        for line in notes_left[:8]:
            note('· ' + line)
    else:
        meta.pop('tidied', None)
        meta.pop('kept_notes', None)

    # remove the folders this run made, if nothing else is in them now
    made = meta.get('made_dirs')
    if made is None:  # runs from before 2.1: every folder the plan names
        made = set()
        for r in plan:
            d = os.path.dirname(r['dst'])
            while d:
                made.add(d)
                d = os.path.dirname(d)
    kept = []  # a folder the system will not let go of (Windows: Thumbs.db in use) is only reported
    for sub in sorted(made, key=lambda d: d.count('/'), reverse=True):
        d = os.path.join(folder, sub)
        try:
            if os.path.isdir(d) and only_junk(d):
                remove_tree(d)
        except OSError:
            kept.append(sub)
    if not left and not notes_left:  # the run's copy inside the folder is no longer needed
        for side in (SIDE,) + OLD_SIDES:
            top = os.path.join(folder, side)
            copy = os.path.join(top, os.path.basename(run))
            try:
                if os.path.isdir(copy):
                    remove_tree(copy)
                if os.path.isdir(top) and only_junk(top):
                    remove_tree(top)
            except OSError:
                kept.append(side)
        if 'made_dirs' in meta:
            meta['made_dirs'] = sorted(set(kept) & set(made))
    # Earlier runs on the merged folders can be undone again. Also when this undo had to leave
    # files: those are not where the earlier runs put them, so their undo only reports them.
    mark_merged(run, meta, folder, on=False)
    if kept:
        note(f'{plural(len(kept), "empty folder")} could not be removed: '
             + ', '.join(kept[:5]) + (' …' if len(kept) > 5 else ''))
    sync()
    meta.pop('dates_done', None)
    meta.pop('verified', None)
    save_meta(run, meta)
    return left


# ====================================================================== wizard

def ask_path():
    say(f'  {st("?", ACCENT, bold=True)} {st("Which folder?", WHITE, bold=True)} '
        f'{st("Drag it into this window, then press Enter", GREY)}')
    raw = input(f'  {st("❯", ACCENT, bold=True)} ').strip()
    if not raw:
        raise Quit
    if raw[0] in '\'"' and raw[-1] == raw[0]:
        raw = raw[1:-1]
    if not WINDOWS:  # backslashes are part of Windows paths
        raw = re.sub(r'\\(.)', r'\1', raw)  # Terminal escapes spaces when you drag
    return os.path.expanduser(raw.rstrip())


def wizard_health(folder):
    """Health check with the fixes a person can choose. Returns a short status for the log."""
    while True:
        h = health_check(folder)
        if h.status == 'internal':
            ok(f'On {OWN_DISK}, no drive check needed')
            return 'internal'
        if h.status == 'ok':
            return 'ok'
        if h.status == 'unavailable':
            return 'skipped'
        if h.status == 'busy' and h.holder == 'terminal':  # trying again cannot help
            warn('This Terminal window is inside the drive, so macOS cannot check it.')
            note('Next time type  cd ~  first, then start voto-sort.')
            if choose('What now?', [{'label': 'Skip the health check'}, {'label': 'Stop'}]) == 1:
                raise Quit
            return 'skipped'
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
            if not MAC:  # repairing needs the drive unmounted and admin rights: the person does it
                if h.text.splitlines() and h.text.splitlines()[-1].startswith(('sudo', 'chkdsk')):
                    note(f'To repair: {h.text.splitlines()[-1]}')
                if choose('What now?', [{'label': 'Continue anyway'}, {'label': 'Stop'}]) == 1:
                    raise Quit
                return 'issues-ignored'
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
        bad('The drive check did not work:')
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
            cached = load_json(cache_path, {})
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
        show_preview(plan, meta['folder'], merge_into(meta))
        say()
        tf = test_batch_folder(plan, merge_into(meta))  # None: no folder small enough to try first (e.g. Just rename)
        opts = ([{'label': 'Start with a small test batch', 'desc': 'recommended'}] if tf else []) + [
            {'label': 'Sort everything now'},
            {'label': 'Change the options'},
            {'label': 'Save the plan and stop', 'desc': 'nothing is moved'}]
        pick = opts[choose('Ready?', opts)]['label']
        if pick == 'Change the options':
            continue
        if pick == 'Save the plan and stop':
            say()
            ok('Plan saved. Nothing was moved.')
            note(f'Later: voto-sort apply "{run}"')
            raise Quit
        return plan, tf if pick.startswith('Start') else None


def test_batch_folder(plan, into=''):
    """A small top folder to sort first and look at. None if there is none smaller than everything."""
    rel = [inner(r['dst'], into) for r in plan]
    counts = collections.Counter(d.split('/')[0] for d in rel if '/' in d)
    small = [(c, f) for f, c in counts.items() if f not in (UNKNOWN, DUPES) and c < len(plan)]
    if not small:
        return None
    small.sort()
    for c, f in small:
        if c >= 5:
            return f
    return small[-1][1]


def show_tidy(removed, kept):
    if removed:
        ok(f'Removed {plural(len(removed), "emptied folder")}: ' + ', '.join(removed))
    for s, what in kept:
        note(f'{s or "."} stays: there is still something in it ({what or "hidden files"})')


def finish_run(run, t0):
    """Dates, verify, and the closing summary."""
    section('Finishing')
    apply_moves(run)  # moves an unplug undid are done again here (nothing to do otherwise)
    set_dates(run)
    show_tidy(*tidy_merge(run))  # after the dates: a run stopped after this is complete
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
            warn('The final drive check could not run (the drive was busy).')
            for i in h.issues:
                note(i)
        elif h.status == 'failed':
            warn('The final drive check did not work:')
            for line in h.text.strip().splitlines()[-4:]:
                note(line)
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


def same_place(meta, folder, mnt, here_id, run):
    """Was this run made on this folder, on this very drive? Also when the drive is now mounted
    under another name. Another card with the same name and folders is not a match."""
    if not meta.get('drive_id') or not meta.get('mountpoint'):  # own disk, or runs from before 2.1
        return meta.get('folder') == folder
    if os.path.relpath(meta['folder'], meta['mountpoint']) != os.path.relpath(folder, mnt):
        return False
    if not here_id:
        here_id.append(drive_id(mnt))
    if here_id[0] == '':  # the system did not say: only the drive the run was made on has its copy
        return has_side_copy(folder, run)
    return here_id[0] == meta['drive_id']


def unfinished(meta, plan, moved):
    """Moving stopped partway, or everything moved but the dates were never set.
    (Skipping the final check does not count: the sort itself is complete.
    Neither does a run that was undone: see undo_unfinished.)"""
    if meta.get('undone'):
        return False
    return 0 < moved < len(plan) or (moved == len(plan) and (
        not meta.get('dates_done') or (meta.get('merge') and 'tidied' not in meta)))  # emptied folders still there


def undo_unfinished(meta, moved):
    """An undo stopped halfway, or had to leave files, and nobody said to leave them."""
    return bool(meta.get('undone')) and moved > 0 and not meta.get('undo_kept')


def offer_earlier_run(match, t0):
    """An earlier run here that did not finish? Offers to continue or undo it.
    Returns True when the person dealt with it (the wizard ends there)."""
    for run in reversed(all_runs()):
        try:
            meta, plan, moved = run_progress(run)
        except Exception:
            continue
        if not plan or not match(meta, run):
            continue
        if unfinished(meta, plan, moved):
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
                if not undo(run):
                    ok('Everything from that run is back where it was.')
                return True
            if moved < len(plan):
                ask_power()
                apply_moves(run)
            finish_run(run, t0)
            return True
        if undo_unfinished(meta, moved):
            section('Unfinished undo found')
            say(f'    {st(plural(moved, "file"), WHITE, bold=True)} '
                f'{st("from an earlier run on", GREY)} {st(time.strftime("%d %b %H:%M", time.localtime(meta["created"])), WHITE)} '
                f'{st("not put back yet", GREY)}')
            c = choose('What now?', [
                {'label': 'Try the undo again', 'desc': 'recommended'},
                {'label': 'Leave them as they are', 'desc': 'and sort what is here'},
                {'label': 'Stop'}])
            if c == 2:
                raise Quit
            if c == 0:
                if not undo(run):
                    ok('Everything from that run is back where it was.')
                return True
            meta['undo_kept'] = time.time()
            save_meta(run, meta)
        break
    return False


def show_drive(folder, mnt, fs):
    du = shutil.disk_usage(folder)
    drive = OWN_DISK[0].upper() + OWN_DISK[1:] if is_internal(mnt) else volume_label(mnt)
    say(f'    {st("Drive ", GREY)}  {st(drive, WHITE)} {st("·", DARK)} {st(fs_name(fs), GREY)} '
        f'{st("·", DARK)} {st(human(du.free) + " free", GREY)}')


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
    refuse_libraries(folder)
    mnt, dev, fs = volume_of(folder)
    say()
    say(f'    {st("Folder", GREY)}  {st(folder, WHITE, bold=True)}')
    show_drive(folder, mnt, fs)

    here_id = []  # asked only when needed: it takes a moment on macOS
    if offer_earlier_run(lambda meta, run: same_place(meta, folder, mnt, here_id, run), t0):
        return

    media, other, subdirs = list_media(folder)
    if not media:
        say()
        ok('Nothing to sort here: no photos or videos directly in this folder.')
        if subdirs:
            note('Subfolders: ' + ', '.join(subdirs[:12]) + (' …' if len(subdirs) > 12 else ''))
            note(f'To sort what is inside them too: voto-sort -m "{folder}"')
        return
    total = sum(file_sizes(folder, media).values())
    say(f'    {st("Found ", GREY)}  {st(plural(len(media), "photo or video", "photos and videos"), WHITE, bold=True)} '
        f'{st("·", DARK)} {st(human(total), GREY)}'
        + (f' {st("·", DARK)} {st(plural(len(subdirs), "subfolder") + " left alone", GREY)}' if subdirs else ''))
    wizard_sort(t0, folder, mnt, lambda health: scan(folder, health))


def ask_power():
    """Moving many files on battery: a flat battery mid-sort is an abrupt stop. Ask to plug in."""
    while on_battery():
        warn(f'The {COMPUTER} is running on battery.')
        c = choose('Plug it in?', [{'label': 'Plugged in, check again', 'desc': 'recommended'},
                                   {'label': 'Continue on battery'}, {'label': 'Stop'}])
        if c == 1:
            break
        if c == 2:
            raise Quit


def wizard_sort(t0, folder, mnt, do_scan):
    """Health check, read, plan, sort, finish. The same for one folder and for a merge."""
    section('Health check')
    health = 'skipped'
    if is_internal(mnt):
        ok(f'On {OWN_DISK}, no drive check needed')
        health = 'internal'
    elif confirm('Check the drive is healthy first?', default=True, extra='recommended'):
        health = wizard_health(folder)

    section('Reading every file')
    note('Read only, nothing is changed')
    run = do_scan(health)
    rows = load_scan(run)
    summary = summarize(rows)
    show_summary(summary)

    plan, tf = wizard_plan(run, summary)
    ask_power()

    section('Sorting')
    if tf:
        moved, left = apply_moves(run, only=tf, label=f'Test: {tf}')
        shown = open_in_file_manager(os.path.join(folder, merge_into(load_meta(run)), tf))
        ok(f'{plural(moved, "file")} moved into {tf}/' + (f' · opened in {FILE_MANAGER}' if shown else ''))
        c = choose('How does it look?', [
            {'label': 'Looks good, sort the rest'},
            {'label': 'Undo the test batch'},
            {'label': 'Stop here', 'desc': 'continue later'}])
        if c == 1:
            if not undo(run):
                ok('Test batch is back where it was.')
            return
        if c == 2:
            raise Quit
    apply_moves(run)
    finish_run(run, t0)


def ask_folders():
    """Several folders, dragged in one after another (or all at once)."""
    say(f'  {st("?", ACCENT, bold=True)} {st("Which folders?", WHITE, bold=True)} '
        f'{st("Drag them into this window, Enter after each, Enter again when done", GREY)}')
    out = []
    while True:
        raw = input(f'  {st("❯", ACCENT, bold=True)} ').strip()
        if not raw:
            if out:
                return out
            raise Quit
        out += split_dragged(raw)


def split_dragged(raw):
    """What dragging folders into a Terminal types: one or more paths, quoted or with \\ before spaces."""
    if WINDOWS:  # Windows Terminal quotes paths that have spaces; backslashes are part of the path
        return [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', raw)]
    import shlex
    try:
        return [os.path.expanduser(x) for x in shlex.split(raw)]
    except ValueError:
        return [os.path.expanduser(raw)]


def merge_match(meta, sources, mnt, here_id, run):
    """Is this an earlier merge of these very folders, on this drive?"""
    m = meta.get('merge')
    if not m:
        return False
    theirs = sorted(os.path.normcase(os.path.relpath(os.path.join(meta['folder'], s), meta['mountpoint']))
                    for s in m['sources'])
    if theirs != sorted(os.path.normcase(os.path.relpath(s, mnt)) for s in sources):
        return False
    here = os.path.normpath(os.path.join(mnt, os.path.relpath(meta['folder'], meta['mountpoint'])))
    return same_place(meta, here, mnt, here_id, run)


def wizard_merge(folders=None, into=None):
    t0 = time.time()
    banner()
    if not T.interactive:
        raise Problem('the guided mode needs a Terminal window. For scripts: voto-sort scan FOLDER FOLDER … --into FOLDER')
    if not folders:
        say()
        folders = ask_folders()
    named = list(dict.fromkeys(os.path.normpath(os.path.abspath(os.path.expanduser(f))) for f in folders))
    mnt = volume_of(named[0])[0]
    say()
    section('Merging')
    total = 0
    for s in named:
        label = f'    {st(os.path.basename(s) + "/", MINT)}{" " * max(1, 22 - len(os.path.basename(s)))}'
        if not os.path.isdir(s):
            say(label + st('not there', AMBER))
            continue
        skipped = []
        media, other = walk_media(s, [''], skipped)
        total += len(media)
        say(label + f'{st(f"{len(media):,}", WHITE)} {st("photos and videos", GREY)}'
            + (f'{st(" · " + plural(len(other), "other file") + " " + verb(len(other), "stays", "stay"), GREY)}'
               if other else '')
            + (f'{st(" · left alone: " + ", ".join(skipped[:2]) + (" …" if len(skipped) > 2 else ""), GREY)}'
               if skipped else ''))

    # an earlier merge of these folders that did not finish? Asked first: it may have removed
    # them already, or made the folder it merges into (so that one is not new any more)
    here_id = []
    if offer_earlier_run(lambda meta, run: merge_match(meta, named, mnt, here_id, run), t0):
        return
    setup = merge_setup(folders, into)  # checks the folders before anything is read
    root = setup['root']
    sources = [os.path.normpath(os.path.join(root, s)) for s in setup['sources']]
    mnt, dev, fs = volume_of(root)
    say(f'    {st("In    ", GREY)}  {st(os.path.commonpath(sources) if len(sources) > 1 else os.path.dirname(sources[0]), WHITE)}')
    show_drive(root, mnt, fs)
    if not total:
        say()
        ok('Nothing to merge: no photos or videos in these folders.')
        return

    while into is None:
        section('Where should they go?')
        default = default_target(sources)
        opts = [(default, f'A new folder: {os.path.basename(default)}', 'next to them · recommended')] \
            if len(sources) > 1 else [(default, f'Into {os.path.basename(default)} itself', 'recommended')]
        opts += [(s, f'Into {os.path.basename(s)}', 'the others join it') for s in sources if s != default]
        opts += [(None, 'A new folder with another name', 'type the name · or drag in a folder')]
        pick = opts[choose('Merge into', [{'label': o[1], 'desc': o[2]} for o in opts])][0]
        if pick is None:
            here = os.path.commonpath(sources) if len(sources) > 1 else os.path.dirname(sources[0])
            say(f'  {st("?", ACCENT, bold=True)} {st("Name of the new folder", WHITE, bold=True)} '
                f'{st(f"(made in {os.path.basename(here) or here}) · or drag in a folder", GREY)}')
            raw = input(f'  {st("❯", ACCENT, bold=True)} ').strip()
            if not raw:
                continue
            if raw[0] in '\'"' or (not WINDOWS and '\\ ' in raw):  # dragged in: quoted or escaped
                raw = (split_dragged(raw) or [raw])[0]
            raw = os.path.expanduser(raw)  # typed: the name as it is, spaces and all
            pick = raw if os.path.isabs(raw) else os.path.join(os.path.commonpath(sources) if len(sources) > 1
                                                               else os.path.dirname(sources[0]), raw)
        try:
            setup = merge_setup(folders, pick)
            into = pick
        except Problem as e:
            warn(str(e))
    setup = merge_setup(folders, into)
    root = setup['root']
    target = os.path.normpath(os.path.join(root, setup['into']))
    say(f'    {st("Into  ", GREY)}  {st(target, WHITE, bold=True)}'
        + (f' {st("· a new folder", GREY)}' if not os.path.isdir(target) else ''))
    note('Exact duplicates across all of them are found. Folders the merge empties are removed at the end.')
    wizard_sort(t0, root, mnt, lambda health: scan(root, health, merge=setup))


# ======================================================================== CLI

def cmd_scan(a):
    banner()
    merge = None
    if len(a.folder) > 1 or a.into:  # a merge
        merge = merge_setup(a.folder, a.into)
        folder = merge['root']
        note(f'Merging {len(merge["sources"])} folders into '
             f'{os.path.normpath(os.path.join(folder, merge["into"]))}')
    else:
        folder = os.path.abspath(os.path.expanduser(a.folder[0]))
    refuse_libraries(folder)
    health = 'skipped'
    if not a.no_health:
        h = health_check(folder)
        health = h.status
        if h.status in ('issues', 'failed', 'busy'):
            for i in h.issues:
                note('· ' + i)
            raise Problem('the drive check did not pass. Fix it first (or use --no-health). Nothing was changed.')
    run = scan(folder, health, merge=merge)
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
    show_preview(plan, meta['folder'], merge_into(meta))
    if info['too_full']:
        raise Problem(f'{", ".join(info["too_full"])} would be too full for FAT32. Try --by month.')
    say()
    tf = test_batch_folder(plan, merge_into(meta))
    note(f'Next: voto-sort apply "{run}"' + (f' --only "{tf}"   (a small test batch)' if tf else ''))


def cmd_apply(a):
    run, p, meta, plan = load_run(a.run)
    if not plan:
        raise Problem('no plan yet. Run: voto-sort plan RUN')
    if on_battery() and not a.allow_battery:
        raise Problem(f'the {COMPUTER} is on battery. Plug it in (or use --allow-battery).')
    moved, left = apply_moves(run, only=a.only)
    if left:
        note(f'{left:,} still to go. Next: voto-sort apply "{run}"')
    else:
        show_tidy(*tidy_merge(run))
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
        runs = [(r, meta, moved) for r, meta, plan, moved in readable_runs() if moved > 0]
        if not runs:
            raise Problem('no run with moved files was found.')
        opts = [{'label': os.path.basename(r), 'desc': f'{moved:,} moved · {meta["folder"]}'}
                for r, meta, moved in runs]
        run = runs[choose('Undo which run?', opts, default=len(runs) - 1)][0]
    meta, plan, moved = run_progress(run)
    if not moved:
        if meta.get('merge'):  # stopped before its first move: earlier runs need not wait for it
            mark_merged(run, meta, meta['folder'], on=False)
        ok('Nothing to undo in that run.')
        return
    where = find_folder(run, meta) or meta['folder']  # the drive may be mounted elsewhere now
    say(f'    {st(where, WHITE, bold=True)}  {st(os.path.basename(run), GREY)}')
    if T.interactive and not confirm(f'Put {plural(moved, "file")} in this folder back as they were?', default=False):
        raise Quit
    left = undo(run)
    if left:
        raise Problem(f'{plural(len(left), "file")} could not be put back (see above). Everything else is back.')
    ok('Everything is back where it was.')


def cmd_status(a):
    run, p, meta, plan = load_run(a.run)
    state = journal_state(p['journal'])
    by = collections.OrderedDict()
    for r in plan:
        d = inner(r['dst'], merge_into(meta))
        top = d.split('/')[0] if '/' in d else '(renamed in place)'
        by.setdefault(top, [0, 0])
        by[top][0] += 1
        by[top][1] += state.get(r['id']) == 'moved'
    say(f'  {st(meta["folder"], WHITE, bold=True)}  {st(str(meta.get("options", "")), GREY)}')
    for top, (n, m) in by.items():
        say(f'    {top:<22} {m:>7,}/{n:,} moved')
    skipped = sum(1 for s in state.values() if s == 'skipped')
    if skipped:
        note(f'{plural(skipped, "file")} left out: changed after the sort started.')
    loose = [i for i, s in state.items() if s in ('start', 'undo-start')]
    if loose:
        warn(f'{len(loose)} move(s) were in progress when a run stopped; the next command settles them.')
    for k in ('dates_done', 'verified'):
        if meta.get(k):
            ok(f'{k.replace("_", " ")} {time.strftime("%d %b %H:%M", time.localtime(meta[k]))}')


def cmd_runs(a):
    runs = readable_runs()
    if not runs:
        ok('No runs yet.')
        return
    for r, meta, plan, moved in runs:
        if meta.get('merged_into'):
            state = f'merged later · {meta["merged_into"]}'
        elif meta.get('undone'):
            state = f'undone · {moved:,} not put back' if moved else 'undone'
        else:
            state = ('verified' if meta.get('verified') else 'moved' if plan and moved == len(plan)
                     else f'{moved:,}/{len(plan):,} moved' if plan else 'scanned')
        where = meta['folder']
        if meta.get('merge'):
            where = (', '.join(os.path.basename(os.path.normpath(os.path.join(where, s))) for s in meta['merge']['sources'])
                     + ' → ' + os.path.normpath(os.path.join(where, meta['merge']['into'])))
        say(f'  {st(os.path.basename(r), WHITE, bold=True)}  {st(state, CYAN)}  {st(where, GREY)}')
        note(r)


def cmd_check(a):
    """photo-sort 1.x compatibility: scan + plan by year."""
    a.no_health = a.no_disk_check
    a.folder, a.into = [a.folder], None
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
        if argv[0] in ('-m', '--merge'):
            mp = argparse.ArgumentParser(prog='voto-sort -m', description='Merge folders (and everything '
                                         'inside them) into one sorted folder. Guided, like voto-sort FOLDER.')
            mp.add_argument('folders', nargs='*')
            mp.add_argument('--into', help='the folder to merge into (default: ask)')
            a = mp.parse_args(argv[1:])
            wizard_merge(a.folders, a.into)
            return 0
        ap = argparse.ArgumentParser(prog='voto-sort', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
        ap.add_argument('--version', action='version', version=f'voto-sort {VERSION}')
        sp = ap.add_subparsers(dest='cmd')
        c = sp.add_parser('scan')
        c.add_argument('folder', nargs='+', help='several folders: merge them into one (see --into)')
        c.add_argument('--into', help='merge: the folder to sort into (default: a new folder Photos next to them)')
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
    except OSError as e:  # the drive went away, is locked or full, ...: a plain message, not a traceback
        say()
        where = f' ({e.filename})' if getattr(e, 'filename', None) else ''
        bad(st(f'stopped: {e.strerror or e}{where}.', WHITE))
        note('Every move so far is logged. Fix the cause (is the drive plugged in, unlocked, not full?), '
             'then run the same command again to continue, or undo.')
        return 1
    except (Quit, KeyboardInterrupt, EOFError):
        cursor(True)
        say()
        say(f'  {st("■", GREY)} {st("Stopped. Nothing more was changed.", GREY)}')
        return 130


if __name__ == '__main__':
    sys.exit(main())
