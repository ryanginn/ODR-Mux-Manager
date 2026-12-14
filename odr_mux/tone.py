"""Built-in test tone: a station's odr-audioenc reads raw PCM from a FIFO the manager writes.

The encoder is an ordinary file input (``--input=<fifo> --format=raw --fifo-silence``), so any
odr-audioenc build can play it. The tone's settings are in the FIFO's name, for example
``/var/tmp/odr-mux-manager-tones/P05.sine.1000Hz.-18dB.fifo``, so the mux config says by itself
what is on air and nothing else has to be kept in step.

Modes:
  sine  the same sine wave on both channels
  ebu   EBU stereo ident (EBU Tech 3304): the left channel breaks for 250 ms every 3 s
  lr    left only, right only, both, then silence, one second each: checks the channel order
"""
from __future__ import annotations

import errno
import math
import os
import re
import stat
import struct
import threading
import time
from pathlib import Path
from typing import Dict, Optional

MODES = {'sine': 'Sine', 'ebu': 'EBU stereo ident', 'lr': 'Left / right / both'}
DEFAULT_DIR = '/var/tmp/odr-mux-manager-tones'
_NAME = re.compile(r'^(?P<key>[A-Za-z0-9_-]+)\.(?P<mode>[a-z]+)\.(?P<freq>\d+)Hz\.(?P<level>-?\d+)dB\.fifo$')


def tone_dir(cfg_or_settings: dict) -> str:
    return (cfg_or_settings or {}).get('tone_dir') or DEFAULT_DIR


def validate(t: dict) -> dict:
    mode = (t.get('mode') or 'sine').lower()
    if mode not in MODES:
        raise ValueError(f'unknown tone {mode}')
    try:
        freq = int(float(t.get('freq') or 1000))
        level = int(float(t.get('level') if t.get('level') not in (None, '') else -18))
    except (TypeError, ValueError):
        raise ValueError('the tone frequency and level must be numbers')
    if not 20 <= freq <= 20000:
        raise ValueError('the tone frequency must be between 20 and 20000 Hz')
    if not -60 <= level <= 0:
        raise ValueError('the tone level must be between -60 and 0 dBFS')
    return {'mode': mode, 'freq': freq, 'level': level}


def path_for(directory: str, key: str, t: dict) -> str:
    t = validate(t)
    key = re.sub(r'[^A-Za-z0-9_-]', '', key or 'tone') or 'tone'
    return str(Path(directory) / f'{key}.{t["mode"]}.{t["freq"]}Hz.{t["level"]}dB.fifo')


def parse(path: Optional[str]) -> Optional[dict]:
    """The tone a FIFO path plays, or None when it isn't one of ours."""
    if not path:
        return None
    m = _NAME.match(os.path.basename(path))
    if not m or m.group('mode') not in MODES:
        return None
    return {'mode': m.group('mode'), 'freq': int(m.group('freq')), 'level': int(m.group('level'))}


def describe(t: dict) -> str:
    return f'{MODES.get(t["mode"], t["mode"])} {t["freq"]} Hz at {t["level"]} dBFS'


def render(t: dict, rate: int = 48000, channels: int = 2) -> bytes:
    """One loop of the tone as 16-bit little-endian PCM. Its length is a whole number of seconds,
    so it repeats without a click for any whole-Hz frequency."""
    amp = 32767 * 10 ** (t['level'] / 20)
    secs = {'sine': 1, 'ebu': 3, 'lr': 4}[t['mode']]
    n = rate * secs
    w = 2 * math.pi * t['freq'] / rate
    out = bytearray()
    pack = struct.Struct('<' + 'h' * channels).pack
    fade = int(rate * 0.005)          # 5 ms ramps on every break, so the breaks don't click
    for i in range(n):
        s = math.sin(w * i) * amp
        left = right = 1.0
        if t['mode'] == 'ebu':
            # left channel off from 0 to 250 ms of each 3 s
            left = _gate(i, 0, rate // 4, fade, invert=True)
        elif t['mode'] == 'lr':
            sec = i // rate
            pos = i - sec * rate
            on = _gate(pos, 0, rate, fade)
            left = on if sec in (0, 2) else 0.0
            right = on if sec in (1, 2) else 0.0
        if channels == 1:
            out += pack(int(s * max(left, right)))
        else:
            out += pack(int(s * left), int(s * right))
    return bytes(out)


def _gate(i, start, end, fade, invert=False):
    """1 inside [start, end) with linear ramps of `fade` samples; inverted: 0 inside."""
    if i < start or i >= end:
        g = 0.0
    else:
        g = min(1.0, (i - start) / fade if fade else 1.0, (end - i) / fade if fade else 1.0)
    return 1.0 - g if invert else g


class _Writer(threading.Thread):
    """Keeps one FIFO fed in real time while an encoder reads it."""

    AHEAD = 0.2      # seconds written ahead of the clock, so the encoder never waits

    def __init__(self, path: str, t: dict, rate: int, channels: int):
        super().__init__(daemon=True, name=f'tone {os.path.basename(path)}')
        self.path, self.t, self.rate, self.channels = path, t, rate, channels
        self.stop_ev = threading.Event()
        self.state = 'waiting for the encoder'

    def stop(self):
        self.stop_ev.set()

    def run(self):
        buf = render(self.t, self.rate, self.channels)
        frame = 2 * self.channels
        per_sec = self.rate * frame
        chunk = per_sec // 50                     # 20 ms
        while not self.stop_ev.is_set():
            try:
                _ensure_fifo(self.path)
                fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as e:
                self.state = 'waiting for the encoder' if e.errno == errno.ENXIO else f'error: {e.strerror}'
                self.stop_ev.wait(1)
                continue
            os.set_blocking(fd, True)
            self.state = 'playing'
            start = time.monotonic()
            sent = 0
            pos = 0
            try:
                while not self.stop_ev.is_set():
                    due = int((time.monotonic() - start + self.AHEAD) * per_sec) // frame * frame
                    while sent < due:
                        n = min(chunk, due - sent, len(buf) - pos)
                        os.write(fd, buf[pos:pos + n])
                        sent += n
                        pos = (pos + n) % len(buf)
                    self.stop_ev.wait(0.02)
            except OSError:          # the encoder went away (EPIPE): wait for it to come back
                self.state = 'waiting for the encoder'
            finally:
                os.close(fd)


def _ensure_fifo(path: str):
    try:
        st = os.stat(path)
        if stat.S_ISFIFO(st.st_mode):
            return
        os.unlink(path)
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    os.mkfifo(path, 0o644)


def ensure_fifos(project) -> list:
    """Create the FIFO of every test tone the project's encoders read. Returns log lines."""
    log = []
    for st in project.stations():
        enc = st.get('encoder') or {}
        if enc.get('tone'):
            try:
                existed = os.path.exists(enc['input'])
                _ensure_fifo(enc['input'])
                if not existed:
                    log.append(f'created the test tone FIFO {enc["input"]}')
            except OSError as e:
                log.append(f'could not create the test tone FIFO {enc["input"]}: {e.strerror}')
    return log


class ToneService:
    """Feeds every tone FIFO that an encoder in the live config reads."""

    def __init__(self, workspace, cfg, interval: float = 3.0):
        self.ws, self.cfg, self.interval = workspace, cfg, interval
        self.writers: Dict[str, _Writer] = {}
        self._stop = threading.Event()
        self._thread = None

    def wanted(self) -> Dict[str, tuple]:
        out = {}
        if not self.ws.configured:
            return out
        for st in self.ws.live().stations():
            enc = st.get('encoder') or {}
            t = enc.get('tone')
            if t:
                out[enc['input']] = (t, enc.get('rate') or 48000, enc.get('channels') or 2)
        return out

    def sync(self):
        try:
            want = self.wanted()
        except Exception:      # a half-written config: try again next time
            return
        for path, w in list(self.writers.items()):
            if path not in want or (w.t, w.rate, w.channels) != want[path] or not w.is_alive():
                w.stop()
                del self.writers[path]
        for path, (t, rate, ch) in want.items():
            if path not in self.writers:
                try:
                    _ensure_fifo(path)
                except OSError:
                    pass          # the writer reports it
                w = _Writer(path, t, rate, ch)
                self.writers[path] = w
                w.start()

    def status(self, path: str) -> Optional[str]:
        w = self.writers.get(path)
        return w.state if w else None

    def start(self):
        def loop():
            while not self._stop.is_set():
                self.sync()
                self._stop.wait(self.interval)
        self._thread = threading.Thread(target=loop, daemon=True, name='tones')
        self._thread.start()

    def stop(self):
        self._stop.set()
        for w in self.writers.values():
            w.stop()
