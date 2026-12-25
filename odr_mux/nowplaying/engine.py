"""Now playing per station: ask the playout what is on air, write the DLS / DL Plus text and hand
slides to odr-padenc so they land with the song.

Settings live in ``<state_dir>/nowplaying.json`` (by station), pictures (logos, carousel slides) in
``<state_dir>/nowplaying/<station>/``.

Timing (everything is timed to when listeners hear the song on DAB, ``delay`` seconds after the
playout starts it):

* DLS text changes when the song reaches DAB air (less its own short time on air), then turns
  through the station's extra messages (studio number, contacts...) while the song plays.
* A slide takes tens of seconds to cross the PAD. When the playout reports the next song and the
  time left, the next song's slide is drawn early and handed to odr-padenc one lead time (its own
  time on air + 1 s) before the song reaches DAB air, so its last byte arrives as the song starts.
  Until then the slides of the song before are held back, so they cannot replace it. The rules
  (hold, skip, drop, cancel) and the reasons end up in the station's slide log.

odr-padenc reads slides from a folder of the manager's own (``<station MOT folder>/np-slides``),
started with ``--sleep 0 --erase``: it sends a slide as soon as one appears and the one before has
finished, and deletes it. The manager writes one slide at a time, so it decides exactly when each
slide goes out, and repeats the current one (and the carousel) in between.
"""
from __future__ import annotations

import collections
import copy
import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Dict, List, Optional

from ..config import atomic_write
from . import render as R
from . import sources as S
from . import text as T
from .timing import Timing

LOOKAHEAD = 180        # draw the next song's slide up to this long before it
HOLD = 45              # keep the early slide on air this long past its song's expected start
GUARD = 120            # ... and drop the song before's slides this much longer
UNSURE_HOLD = 15       # keep the last good song this long through answers caught between songs
RETIME = 2.0           # re-time a pending early slide when its song moves by more than this
ASSETS = ('logo', 'square', 'idle')
MAX_ASSET = 4 * 1024 * 1024
MAX_CAROUSEL = 30
NP_PREFIX = 'np-'
IMAGE_EXT = ('.jpg', '.jpeg', '.png')


class NowPlayingError(ValueError):
    pass


DEFAULTS = {
    'enabled': False, 'mode': 'source', 'delay': 0.0,
    'source': {'kind': '', 'url': '', 'username': '', 'password': '', 'station': '', 'swap_outside': False,
               'poll': 5, 'grace': 30, 'separator': ' / ', 'skip': None, 'music': None, 'music_playlists': [],
               'fields': {}, 'use_crossfade': True, 'order': 'artist_title', 'split': ' - '},
    'url': {'slide': '', 'dls': '', 'poll': 10},
    'dls': {'enabled': True, 'template': '[{artist} - ]{title}', 'fallback': '{station}', 'nonmusic': 'fallback',
            'dlplus': True, 'cycle': [], 'np_secs': 20, 'msg_secs': 8},
    'slides': {'enabled': True, 'layout': 'default', 'colour': '', 'idle_colour': '#000000', 'budget': 20000,
               'itunes': False, 'interval': 10, 'early': True, 'carousel': True},
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(out.get(k), dict) and isinstance(v, dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _num(v, lo, hi, default, name, cast=float):
    if v in (None, ''):
        return default
    try:
        x = cast(v)
    except (TypeError, ValueError):
        raise NowPlayingError(f'{name} must be a number.')
    if not lo <= x <= hi:
        raise NowPlayingError(f'{name} must be {lo}..{hi}.')
    return x


def _words(v, limit=40) -> List[str]:
    if isinstance(v, str):
        v = v.split(',')
    return [str(x).strip()[:60] for x in (v or []) if str(x).strip()][:limit]


def validate(conf: dict, old: Optional[dict] = None) -> dict:
    """Clean a config posted by the UI. A blank password keeps the stored one."""
    c = _merge(DEFAULTS, conf or {})
    out = {'enabled': bool(c['enabled']), 'mode': 'url' if c['mode'] == 'url' else 'source',
           'delay': round(_num(c['delay'], 0, 600, 0.0, 'The delay'), 1)}
    s = c['source']
    kind = s.get('kind') or ''
    if kind and kind not in S.KINDS:
        raise NowPlayingError('Unknown input.')
    url = str(s.get('url') or '').strip()[:2000]
    if url and not re.match(r'^https?://\S+$', url, re.I) and not (kind == 'radioboss' and re.match(r'^[\w.-]+(:\d+)?$', url)):
        raise NowPlayingError('The input address must start with http:// or https://')
    pw = str(s.get('password') or '')
    if not pw and old:
        pw = (old.get('source') or {}).get('password') or ''
    fields = {k: str(v).strip()[:200] for k, v in (s.get('fields') or {}).items() if k in S.JSON_FIELDS and str(v).strip()}
    out['source'] = {
        'kind': kind, 'url': url, 'username': str(s.get('username') or '').strip()[:200], 'password': pw[:200],
        'station': str(s.get('station') or '').strip()[:100], 'swap_outside': bool(s.get('swap_outside')),
        'poll': _num(s.get('poll'), 2, 60, 5, 'The poll interval', int),
        'grace': _num(s.get('grace'), 0, 600, 30, 'The grace period', int),
        'separator': str(s.get('separator') or ' / ')[:8],
        'skip': None if s.get('skip') is None else _words(s['skip']),
        'music': None if s.get('music') is None else _words(s['music']),
        'music_playlists': _words(s.get('music_playlists')), 'fields': fields,
        'use_crossfade': s.get('use_crossfade') is not False,
        'order': 'title_artist' if s.get('order') == 'title_artist' else 'artist_title',
        'split': str(s.get('split') or ' - ')[:8],
    }
    if out['enabled'] and out['mode'] == 'source':
        if not kind:
            raise NowPlayingError('Choose an input.')
        if not url and kind != 'stream':
            raise NowPlayingError('Enter the address of the input.')
        if kind == 'json' and not (fields.get('title') or fields.get('text')):
            raise NowPlayingError('Custom JSON: set the path of the title (or of an "Artist - Title" text).')
    u = c['url']
    out['url'] = {'slide': str(u.get('slide') or '').strip()[:2000], 'dls': str(u.get('dls') or '').strip()[:2000],
                  'poll': _num(u.get('poll'), 2, 600, 10, 'The URL poll interval', int)}
    for k in ('slide', 'dls'):
        if out['url'][k] and not re.match(r'^https?://\S+$', out['url'][k], re.I):
            raise NowPlayingError(f'The {k} URL must start with http:// or https://')
    if out['enabled'] and out['mode'] == 'url' and not (out['url']['slide'] or out['url']['dls']):
        raise NowPlayingError('Enter a slide URL, a DLS URL or both.')
    d = c['dls']
    for k in ('template', 'fallback'):
        p = T.problem(str(d.get(k) or ''))
        if p:
            raise NowPlayingError(f'DLS {"template" if k == "template" else "fallback text"}: {p}')
    cycle = []
    for m in (d.get('cycle') or [])[:20]:
        m = str(m or '').strip()[:300]
        if not m:
            continue
        p = T.problem(m)
        if p:
            raise NowPlayingError(f'DLS message "{m[:30]}": {p}')
        cycle.append(m)
    out['dls'] = {'enabled': d.get('enabled') is not False, 'template': str(d.get('template') or '')[:300],
                  'fallback': str(d.get('fallback') or '')[:300],
                  'nonmusic': 'show' if d.get('nonmusic') == 'show' else 'fallback',
                  'dlplus': d.get('dlplus') is not False, 'cycle': cycle,
                  'np_secs': _num(d.get('np_secs'), 5, 600, 20, 'How long the song shows', int),
                  'msg_secs': _num(d.get('msg_secs'), 3, 120, 8, 'How long each message shows', int)}
    sl = c['slides']
    colour = str(sl.get('colour') or '').strip()
    idle = str(sl.get('idle_colour') or '#000000').strip()
    for name, v in (('Slide colour', colour), ('Background colour', idle)):
        if v and not re.fullmatch(r'#[0-9a-fA-F]{6}', v):
            raise NowPlayingError(f'{name}: use #rrggbb.')
    out['slides'] = {'enabled': sl.get('enabled') is not False,
                     'layout': sl.get('layout') if sl.get('layout') in R.LAYOUTS else 'default',
                     'colour': colour, 'idle_colour': idle or '#000000',
                     'budget': _num(sl.get('budget'), 5000, R.MAX_BYTES, 20000, 'The slide size', int),
                     'itunes': bool(sl.get('itunes')),
                     'interval': _num(sl.get('interval'), 0, 600, 10, 'The gap between slides', int),
                     'early': sl.get('early') is not False, 'carousel': sl.get('carousel') is not False}
    return out


def masked(conf: dict) -> dict:
    c = copy.deepcopy(conf)
    pw = (c.get('source') or {}).get('password')
    if 'source' in c:
        c['source']['password'] = ''
        c['source']['has_password'] = bool(pw)
    return c


def song_key(t: Optional[dict]) -> str:
    if not t:
        return ''
    return f'{t.get("artist", "")}|{t.get("title", "")}'.lower()


# =================================================================================================
class Run:
    """One station's now playing: its polls, history, DLS and slide timeline."""

    def __init__(self, np: 'NowPlaying', sid: str):
        self.np, self.sid = np, sid
        self.conf: dict = {}
        self.info: dict = {}
        self.timing: Optional[Timing] = None
        self.lock = threading.RLock()
        self.log = collections.deque(maxlen=20)
        self.reset()

    def reset(self):
        self.poll_due = 0.0
        self.polling = False
        self.answered = False
        self.error = None
        self.last_poll = None
        self.last_good = None          # (t, record)
        self.cd = None                 # countdown: (key, reported, anchor)
        self.unsure_since = None
        self.first_seen: Dict[str, float] = {}
        self.history: List[tuple] = []  # (t, record)
        # DLS
        self.dls_state = None
        self.dls_item = None
        self.toggle = 0
        self.dls_phase_start = 0.0
        self.dls_text = ''
        # slides
        self.cache: Dict[str, dict] = collections.OrderedDict()
        self.rendering: set = set()
        self.air_key: Optional[str] = None     # the song on DAB air ('' = nothing / not a song)
        self.air_track = None
        self.want = None               # key to send as soon as its slide is ready
        self.busy_until = 0.0
        self.pending = None            # early slide planned: {key, track, air_at, next_at}
        self.early = None              # early slide sent: {key, air_at, prev}
        self.guard = None              # {key, until}: the song before's slides are dropped
        self.rot = 0
        self.seq = int(time.time()) % 100000
        self.url_slide = None          # (hash, bytes, ext) in URL mode
        self.url_dls = None
        self.url_seen = None           # when the URLs were last read
        self.waiting_noted = False     # the 'odr-padenc is not reading the folder' note is in the log
        self.url_due = 0.0
        self.last_sent = None

    def note(self, what: str, msg: str):
        self.log.appendleft({'t': time.time(), 'what': what, 'msg': msg})

    # --------------------------------------------------------------------------------------- helpers
    @property
    def delay(self) -> float:
        return float(self.conf.get('delay') or 0)

    def music_rule(self) -> List[str]:
        src = self.conf.get('source') or {}
        rule = src.get('music')
        if rule is None:
            rule = S.DEFAULT_MUSIC.get(src.get('kind'), [])
        if src.get('kind') == 'stream' and rule == []:
            rule = ['music']
        return [r.lower() for r in rule]

    def is_music(self, t: Optional[dict]) -> bool:
        if not t or not (t.get('title') or t.get('artist')):
            return False
        rule = self.music_rule()
        return not rule or (t.get('category') or 'music').lower() in rule

    def record_at(self, t: float) -> Optional[tuple]:
        """The answer that was current at ``t``. Before the first answer (just started), the first one:
        whatever was playing then was most likely already playing."""
        rec = self.history[0] if self.history else None
        for ts, r in self.history:
            if ts <= t:
                rec = (ts, r)
            else:
                break
        return rec

    def extra_values(self, rec: Optional[dict]) -> Dict[str, str]:
        v = {'station': self.info.get('label') or '', 'station_short': self.info.get('shortlabel') or ''}
        if rec and rec.get('presenter'):
            v['presenter'] = rec['presenter']
        return v

    # --------------------------------------------------------------------------------------- polling
    def poll_conf(self) -> dict:
        src = dict(self.conf.get('source') or {})
        if src.get('kind') == 'stream':
            enc = self.info.get('encoder') or {}
            if src.get('url'):
                src['url_override'] = True
            else:
                src['url'] = enc.get('input') or ''
                if enc.get('icy_text'):
                    src['_icy_file'] = enc['icy_text']
        return src

    def poll_now(self, now: float):
        try:
            rec = S.poll(self.poll_conf(), self.np.tags)
            self.accept(rec, time.time() if self.np.realtime else now)
        except S.SourceError as e:
            self.failed(str(e), time.time() if self.np.realtime else now)
        except Exception as e:      # never let one station stop the rest
            self.failed(f'{type(e).__name__}: {e}', time.time() if self.np.realtime else now)
        finally:
            self.polling = False

    def accept(self, rec: dict, t: float):
        with self.lock:
            self.answered, self.error, self.last_poll = True, None, t
            cur = rec.get('current')
            if cur is not None:
                k = song_key(cur)
                self.first_seen.setdefault(k, t)
                if len(self.first_seen) > 50:
                    for old in list(self.first_seen)[:-20]:
                        self.first_seen.pop(old, None)
            # the countdown keeps running between identical answers
            if cur is not None and cur.get('remaining') is not None:
                key = rec.get('key') or song_key(cur)
                rep = cur['remaining']
                if self.cd and self.cd[0] == key and abs(self.cd[1] - rep) < 0.01:
                    cur['remaining'] = max(0.0, rep - (t - self.cd[2]))
                else:
                    self.cd = (key, rep, t)
            else:
                self.cd = None
            if rec.get('unsure') and self.last_good:
                if self.unsure_since is None:
                    self.unsure_since = t
                if t - self.unsure_since < UNSURE_HOLD:
                    if self.last_good[1].get('current') != cur:
                        self.note('kept', f'kept the last song: the answer looks caught between two songs ({rec["unsure"]})')
                    self.push(t, self._aged(self.last_good, t))
                    return
            self.unsure_since = None
            self.last_good = (t, rec)
            self.push(t, rec)

    def _aged(self, good: tuple, t: float) -> dict:
        rec = copy.deepcopy(good[1])
        cur = rec.get('current')
        if cur and cur.get('remaining') is not None:
            cur['remaining'] = max(0.0, cur['remaining'] - (t - good[0]))
        return rec

    def failed(self, err: str, t: float):
        with self.lock:
            first = not self.answered
            self.answered, self.error, self.last_poll = True, err, t
            grace = (self.conf.get('source') or {}).get('grace', 30)
            if self.last_good and t - self.last_good[0] <= grace:
                self.push(t, self._aged(self.last_good, t))
            else:
                if first or (self.history and self.history[-1][1].get('current') is not None):
                    self.note('error', f'input failed: {err}')
                self.push(t, S.record(None, None, via=f'input failed: {err}'))

    def push(self, t: float, rec: dict):
        self.history.append((t, rec))
        keep = t - self.delay - 600
        while len(self.history) > 2 and self.history[1][0] < keep:
            self.history.pop(0)
        if len(self.history) > 2000:
            del self.history[:len(self.history) - 2000]

    # --------------------------------------------------------------------------------------- tick
    def tick(self, now: float):
        if self.conf.get('mode') == 'url':
            self.tick_url(now)
        elif not self.polling and now >= self.poll_due:
            self.poll_due = now + (self.conf.get('source') or {}).get('poll', 5)
            self.polling = True
            self.np.spawn(self.poll_now, now)
        with self.lock:
            if self.conf.get('mode') != 'url' and not self.answered:
                return              # wait for the first answer rather than flash the fallback
            if (self.conf.get('dls') or {}).get('enabled'):
                self.tick_dls(now)
            if (self.conf.get('slides') or {}).get('enabled'):
                self.tick_slides(now)

    # --------------------------------------------------------------------------------------- DLS
    def dls_now(self, now: float):
        """(text, tags, item key, running) of the now-playing text for what is on DAB air."""
        d = self.conf['dls']
        if self.conf.get('mode') == 'url':
            return None
        lead = self.timing.dls_lead() if self.timing else 0
        got = self.record_at(now - self.delay + lead)
        rec = got[1] if got else None
        cur = rec.get('current') if rec else None
        vals = self.extra_values(rec)
        music = self.is_music(cur)
        if music:
            tpl, track = d['template'], cur
        elif cur and d['nonmusic'] == 'show' and cur.get('title'):
            tpl, track = d['template'], cur
        else:
            tpl, track = d['fallback'], None
        nxt = rec.get('upcoming') if rec else None
        runs = T.render(tpl, T.values_for(track, nxt, vals))
        return runs, song_key(track) if track else '', music, vals

    def unit(self) -> str:
        enc = self.info.get('encoder') or {}
        return 'utf-8' if enc.get('raw_dls') and str(enc.get('charset') or '15') == '15' else 'chars'

    def tick_dls(self, now: float):
        path = self.info.get('dls_file')
        if not path:
            return
        d = self.conf['dls']
        if self.conf.get('mode') == 'url':
            if self.url_dls is None:
                return
            content = self.url_dls
            item = hashlib.sha1(content.encode()).hexdigest()
            text = content
        else:
            try:
                runs, item, music, vals = self.dls_now(now)
            except T.TemplateError as e:
                self.error = f'DLS template: {e}'
                return
            if item != self.dls_item:
                self.dls_item = item
                self.toggle ^= 1
                self.dls_phase_start = now
            # turn through the extra messages while the song plays
            cycle = d.get('cycle') or []
            if cycle:
                period = d['np_secs'] + d['msg_secs'] * len(cycle)
                pos = (now - self.dls_phase_start) % period
                if pos >= d['np_secs']:
                    i = int((pos - d['np_secs']) // d['msg_secs'])
                    try:
                        runs = T.render(cycle[min(i, len(cycle) - 1)], T.values_for(None, None, vals))
                    except T.TemplateError:
                        pass
            text, tags = T.finish(runs, self.unit())
            content = T.dls_file(text, tags, d['dlplus'], self.toggle, music)
        if content == self.dls_state:
            return
        try:
            _write(Path(path), content.encode('utf-8'))
            Path(path + '.REQUEST_DLS_REREAD').touch()
            self.dls_state, self.dls_text = content, text.strip().split('\n')[-1]
        except OSError as e:
            self.error = f'cannot write {path}: {e.strerror}'

    # --------------------------------------------------------------------------------------- slides
    def slide_for(self, key: Optional[str], track: Optional[dict], now: float) -> Optional[dict]:
        """The encoded slide for a song key ('' = between songs), drawing it in the background."""
        ck = key if key else '\x00idle'
        hit = self.cache.get(ck)
        if hit:
            self.cache.move_to_end(ck)
            return hit
        if ck not in self.rendering:
            self.rendering.add(ck)
            self.np.spawn(self._render, ck, track)
        return None

    def _render(self, ck: str, track: Optional[dict]):
        try:
            sl = self.conf['slides']
            assets = self.np.assets(self.sid)
            opts = {'colour': sl.get('colour'), 'idle_colour': sl.get('idle_colour')}
            warns: List[str] = []
            if ck == '\x00idle':
                img = R.render_idle(R.Context({}, None, assets, opts), warns.append)
            else:
                art = self.np.cover(track, sl.get('itunes'))
                vals = T.values_for(track, None, self.extra_values(None))
                img, warns = R.render(sl['layout'], R.Context(vals, art, assets, opts), self.np.fonts)
            data, ext = R.encode(img, sl['budget'])
            with self.lock:
                self.cache[ck] = {'data': data, 'ext': ext, 'size': len(data), 'warnings': warns,
                                  'title': 'between songs' if ck == '\x00idle' else
                                  ' - '.join(x for x in ((track or {}).get('artist'), (track or {}).get('title')) if x)}
                while len(self.cache) > 8:
                    self.cache.popitem(last=False)
        except Exception as e:
            with self.lock:
                self.error = f'slide: {e}'
        finally:
            with self.lock:
                self.rendering.discard(ck)

    def on_air(self, size: int) -> float:
        return self.timing.on_air(size) if self.timing and self.timing.ok() else 5.0

    def lead(self, size: int) -> float:
        return self.timing.lead(size) if self.timing and self.timing.ok() else 6.0

    def send(self, slide: dict, now: float, what: Optional[str], msg: str = '') -> bool:
        d = self.info.get('np_dir')
        if not d or not self.info.get('ready'):
            return False
        d = Path(d)
        try:
            d.mkdir(parents=True, exist_ok=True)
            old = [p for p in d.iterdir() if p.name.startswith(NP_PREFIX)]
            for p in old:            # an older slide still waiting is dropped, never sent late
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
            if old and what:
                self.note('dropped', f'dropped a slide odr-padenc had not taken yet ({old[0].name})')
            self.seq = (self.seq + 1) % 1000000
            name = f'{NP_PREFIX}{self.seq:06d}.{slide["ext"]}'
            tmp = d.parent / f'.{NP_PREFIX}{self.sid}.tmp'     # outside the folder odr-padenc reads
            tmp.write_bytes(slide['data'])
            os.chmod(tmp, 0o644)
            os.replace(tmp, d / name)
        except OSError as e:
            self.error = f'cannot write a slide to {d}: {e.strerror}'
            return False
        start = max(now, self.busy_until)
        self.busy_until = start + self.on_air(slide['size'])
        self.last_sent = {'t': now, 'title': slide.get('title'), 'size': slide['size'], 'done': self.busy_until}
        if what:
            self.note(what, msg or f'{slide.get("title")} ({slide["size"] // 1024} kB, '
                                     f'{self.on_air(slide["size"]):.0f} s on air)')
        return True

    def carousel(self) -> List[dict]:
        if not self.conf['slides'].get('carousel'):
            return []
        return self.np.carousel_slides(self.sid, self.conf['slides']['budget'])

    def tick_slides(self, now: float):
        if not self.info.get('ready'):
            if not self.waiting_noted and (self.want or self.air_key is not None or self.url_slide):
                self.note('waiting', f'odr-padenc does not read {self.info.get("np_dir") or "the slide folder"} yet: '
                                     'slides go out once it does (Slides › odr-padenc, then Apply)')
                self.waiting_noted = True
            return
        self.waiting_noted = False
        sl = self.conf['slides']
        if self.conf.get('mode') == 'url':
            if self.url_slide and self.want == 'url':
                if self.send(self.url_slide, now, 'sending', 'the slide from the URL changed'):
                    self.want = None
            self._rotate(now, self.url_slide)
            return
        air_t = now - self.delay
        got = self.record_at(air_t)
        rec = got[1] if got else None
        cur = rec.get('current') if rec else None
        key = song_key(cur) if self.is_music(cur) else ''
        if key != self.air_key:
            prev, self.air_key, self.air_track = self.air_key, key, cur if key else None
            if key and self.early and self.early['key'] == key:
                self.note('skipped', f'skipped {cur.get("title")}: its slide went out early')
                self.guard = {'key': prev, 'until': self.early['air_at'] + HOLD + GUARD}
                self.early = None
                self.want = None
            else:
                if self.pending and self.pending['key'] == key:
                    self.note('cancelled', 'the song started before its early slide was due: sending it now')
                    self.pending = None
                # a jingle or advert before the song keeps the early slide; a different song ends it
                if self.early and key and self.early['key'] != key:
                    self.early = None
                if not (self.guard and self.guard['key'] == key and now < self.guard['until']):
                    self.want = key
        # the early slide's song never came: the hold ends and the held slide goes out
        if self.early and now > self.early['air_at'] + HOLD:
            self.note('held', f'{self.early["title"]} has not arrived {HOLD} s after it was due: the hold ends')
            self.guard = {'key': self.early['prev'], 'until': self.early['air_at'] + HOLD + GUARD}
            self.early = None
            self.want = self.air_key
            self._send_want(now, force=True)
            return
        self._send_want(now)
        if sl.get('early'):
            self._plan(now)
            self._send_early(now)
        if not self.early and self.want is None:
            cur_slide = self.slide_for(self.air_key, self.air_track, now)
            self._rotate(now, cur_slide)

    def _send_want(self, now: float, force=False):
        if self.want is None:
            return
        slide = self.slide_for(self.want, self.air_track if self.want else None, now)
        if slide is None:
            return
        if self.early and not force:
            self.note('held', f'held {slide.get("title")}: the early slide for {self.early["title"]} is on air')
            self.want = None
            return
        if self.send(slide, now, 'sending'):
            self.want = None
            self.rot = 1

    def _rotate(self, now: float, cur_slide: Optional[dict]):
        if now < self.busy_until + self.conf['slides']['interval']:
            return
        items = []
        extra = self.carousel()
        if cur_slide:
            items.append(cur_slide)
        for c in extra:          # the now-playing slide between each carousel slide
            items.append(c)
            if cur_slide and len(extra) > 1:
                items.append(cur_slide)
        if not items:
            return
        item = items[self.rot % len(items)]
        if self.pending and 'send_at' in self.pending and now + self.on_air(item['size']) > self.pending['send_at']:
            return              # would still be crossing the PAD when the early slide is due
        if item is cur_slide and self.guard and self.air_key == self.guard['key'] and now < self.guard['until']:
            return
        self.rot += 1
        self.send(item, now, None)

    def _plan(self, now: float):
        if not self.history:
            return
        t0, rec = self.history[-1]
        cur, nxt = rec.get('current'), rec.get('upcoming')
        if not cur or cur.get('remaining') is None or not nxt or not (nxt.get('title') and nxt.get('artist')):
            return
        if nxt.get('category') and not self.is_music(nxt):
            return
        gap = nxt.get('gap', 0.0)
        if gap is None:
            return              # something of unknown length plays first: send it when the song starts
        rem = cur['remaining'] - max(0.0, now - t0)
        if rem < 0 or rem + gap > LOOKAHEAD:
            return
        ck = song_key(cur)
        # the announced song has started at the playout but not reached DAB air yet (the delay), or
        # its early slide is out and it has not arrived: keep that plan, the one after comes later
        if (self.pending and self.pending['key'] == ck) or (self.early and self.early['key'] != self.air_key):
            return
        if rem < UNSURE_HOLD and t0 - self.first_seen.get(ck, t0) < UNSURE_HOLD and cur.get('remaining', 0) < UNSURE_HOLD:
            return              # a new song with little left, seen only just now: caught between two
        nkey = song_key(nxt)
        if nkey == self.air_key or (self.early and self.early['key'] == nkey):
            return
        next_at = now + rem + gap
        air_at = next_at + self.delay
        p = self.pending
        if p and p['key'] == nkey:
            if abs(p['air_at'] - air_at) > RETIME:
                self.note('early', f'{nxt.get("title")} moved by {air_at - p["air_at"]:+.0f} s: re-timed')
                p['air_at'] = air_at
                p.pop('send_at', None)
        else:
            if p and not p.get('sent'):
                self.note('early', f'replaced the early slide for {p["title"]}: the next song changed')
            self.pending = {'key': nkey, 'track': nxt, 'air_at': air_at, 'title': nxt.get('title')}

    def _send_early(self, now: float):
        p = self.pending
        if not p:
            return
        slide = self.slide_for(p['key'], p['track'], now)
        if slide is None:
            return
        p['send_at'] = p['air_at'] - self.lead(slide['size'])
        if now < p['send_at']:
            return
        if self.send(slide, now, 'early', f'{slide["title"]}: handed in {p["air_at"] - now:.0f} s before it reaches '
                                         f'DAB air ({slide["size"] // 1024} kB, {self.on_air(slide["size"]):.0f} s on air)'):
            self.early = {'key': p['key'], 'air_at': p['air_at'], 'prev': self.air_key, 'title': p['title']}
            self.pending = None

    # --------------------------------------------------------------------------------------- URL mode
    def tick_url(self, now: float):
        if self.polling or now < self.url_due:
            return
        self.url_due = now + self.conf['url']['poll']
        self.polling = True
        self.np.spawn(self._poll_url)

    def _poll_url(self):
        u, budget = self.conf['url'], self.conf['slides']['budget']
        try:
            err = None
            if u.get('slide'):
                try:
                    data = S.fetch(u['slide'], self.conf.get('source') or {}, R.MAX_BYTES * 40, 'image/*')
                    h = hashlib.sha1(data).hexdigest()
                    if not self.url_slide or self.url_slide['hash'] != h:
                        out, ext = R.fit_slide(data, budget)
                        with self.lock:
                            self.url_slide = {'hash': h, 'data': out, 'ext': ext, 'size': len(out), 'title': 'slide from the URL'}
                            self.want = 'url'
                except (S.SourceError, R.RenderError) as e:
                    err = f'slide URL: {e}'
            if u.get('dls'):
                try:
                    raw = S.fetch(u['dls'], self.conf.get('source') or {}, 16384).decode('utf-8', 'replace')
                    with self.lock:
                        self.url_dls = _clean_dls(raw)
                except S.SourceError as e:
                    err = f'DLS URL: {e}'
            with self.lock:
                self.error, self.answered, self.last_poll = err, True, time.time()
                self.url_seen = self.last_poll
        finally:
            self.polling = False

    # --------------------------------------------------------------------------------------- status
    def status(self, now: float) -> dict:
        with self.lock:
            got = self.record_at(now - self.delay)
            latest = self.history[-1] if self.history else None
            out = {'error': self.error, 'last_poll': self.last_poll, 'answered': self.answered,
                   'on_air': got[1] if got else None, 'latest': latest[1] if latest else None,
                   'dls': self.dls_text, 'log': list(self.log), 'ready': bool(self.info.get('ready')),
                   'busy_until': self.busy_until, 'last_sent': self.last_sent,
                   'timing': self.timing.describe() if self.timing else None}
            if self.conf.get('mode') == 'url':
                us = self.url_slide
                out['url'] = {'slide': {'size': us['size'], 'ext': us['ext'], 'hash': us['hash'][:12]} if us else None,
                              'dls': describe_dls(self.url_dls) if self.url_dls else None, 'seen': self.url_seen,
                              'dls_on': bool((self.conf.get('dls') or {}).get('enabled')) and bool(self.conf['url'].get('dls')),
                              'slide_on': bool((self.conf.get('slides') or {}).get('enabled')) and bool(self.conf['url'].get('slide'))}
            if self.pending:
                out['pending'] = {k: self.pending[k] for k in ('title', 'air_at', 'send_at') if k in self.pending}
            if self.early:
                out['early'] = {'title': self.early['title'], 'air_at': self.early['air_at']}
            ws = [w for c in self.cache.values() for w in c.get('warnings', [])]
            out['warnings'] = sorted(set(ws))
            return out


def describe_dls(content: str) -> dict:
    """The label and DL Plus tags of an odr-padenc DLS file, for showing on the page."""
    tags, text = [], content.strip()
    m = re.match(r'##### parameters \{ #####\n(.*?)\n##### parameters \} #####\n?(.*)', content, re.S)
    if m:
        text = m.group(2).strip()
        raw = text.encode('utf-8')
        for line in m.group(1).split('\n'):
            t = re.fullmatch(r'DL_PLUS_TAG=(\d+) (\d+) (\d+)', line.strip())
            if t:
                c, st, ln = (int(x) for x in t.groups())
                tags.append({'type': c, 'name': T.TAG_NAMES.get(c, str(c)),
                             'text': raw[st:st + ln + 1].decode('utf-8', 'replace')})
    return {'text': text, 'tags': tags}


def _clean_dls(raw: str) -> str:
    """A DLS file from a URL: an odr-padenc parameters block is kept, the label cut to one line."""
    raw = raw.replace('\r\n', '\n').lstrip('\ufeff')
    lines = raw.split('\n')
    head = []
    if lines and lines[0].strip() == '##### parameters { #####':
        i = 1
        while i < len(lines) and lines[i].strip() != '##### parameters } #####' and i < 40:
            if re.fullmatch(r'DL_PLUS(_ITEM_TOGGLE|_ITEM_RUNNING)?=\d|DL_PLUS_TAG=\d{1,2} \d{1,3} \d{1,3}', lines[i].strip()):
                head.append(lines[i].strip())
            i += 1
        lines = lines[i + 1:]
    text = ' '.join(' '.join(lines).split())[:256]
    if head:
        return '##### parameters { #####\n' + '\n'.join(head) + '\n##### parameters } #####\n' + text + '\n'
    return text + '\n'


def _write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('.' + path.name + '.np.tmp')
    tmp.write_bytes(data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


# =================================================================================================
class NowPlaying:
    """All stations' now playing. ``realtime=False`` (tests): polls and renders run inline."""

    def __init__(self, ws, cfg: dict, realtime: bool = True):
        self.ws, self.cfg, self.realtime = ws, cfg, realtime
        state = Path(cfg['state_dir'])
        self.path = state / 'nowplaying.json'
        self.dir = state / 'nowplaying'
        self.fonts = R.Fonts(state / 'fonts')
        self.tags = S.TagCache()
        self.lock = threading.RLock()
        self.runs: Dict[str, Run] = {}
        self._confs = None
        self._conf_mtime = None
        self._info_due = 0.0
        self._covers = collections.OrderedDict()
        self._carousel = {}
        self._stop = threading.Event()
        self._thread = None

    # ------------------------------------------------------------------------------------ storage
    def configs(self) -> dict:
        try:
            st = self.path.stat().st_mtime_ns
        except FileNotFoundError:
            return {}
        if self._confs is None or st != self._conf_mtime:
            try:
                self._confs = json.loads(self.path.read_text())
            except ValueError:
                self._confs = {}
            self._conf_mtime = st
        return self._confs

    def get(self, sid: str) -> dict:
        return _merge(DEFAULTS, self.configs().get(sid) or {})

    def put(self, sid: str, conf: Optional[dict]):
        with self.lock:
            all_ = dict(self.configs())
            if conf is None:
                all_.pop(sid, None)
            else:
                all_[sid] = conf
            atomic_write(self.path, json.dumps(all_, indent=1), mode=0o640)
            self._confs = None
            run = self.runs.pop(sid, None)
            if run is not None and conf is not None and conf.get('enabled'):
                # keep the timeline (what is on air) but drop drawn slides: the design may have changed
                run.conf = conf
                with run.lock:
                    run.cache.clear()
                    run.dls_state = None
                    run.poll_due = 0
                    run.url_due = 0
                    run.url_slide = None
                self.runs[sid] = run

    def rename(self, old: str, new: str):
        if old == new:
            return
        with self.lock:
            all_ = dict(self.configs())
            if old in all_:
                all_[new] = all_.pop(old)
                atomic_write(self.path, json.dumps(all_, indent=1), mode=0o640)
                self._confs = None
            self.runs.pop(old, None)
            if (self.dir / old).is_dir() and not (self.dir / new).exists():
                (self.dir / old).rename(self.dir / new)

    def remove(self, sid: str):
        self.put(sid, None)

    # ------------------------------------------------------------------------------------ pictures
    def asset_path(self, sid: str, name: str) -> Path:
        if name not in ASSETS or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', sid):
            raise NowPlayingError('Unknown picture.')
        return self.dir / sid / f'{name}.img'

    def assets(self, sid: str) -> Dict[str, bytes]:
        out = {}
        for n in ASSETS:
            p = self.asset_path(sid, n)
            if p.is_file():
                out[n] = p.read_bytes()
        return out

    def put_asset(self, sid: str, name: str, data: Optional[bytes]):
        p = self.asset_path(sid, name)
        if data is None:
            p.unlink(missing_ok=True)
        else:
            if len(data) > MAX_ASSET:
                raise NowPlayingError('Pictures are at most 4 MB.')
            try:
                R.load_image(data)
            except R.RenderError as e:
                raise NowPlayingError(str(e))
            _write(p, data)
        self._invalidate(sid)

    def carousel_dir(self, sid: str) -> Path:
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', sid):
            raise NowPlayingError('Unknown station.')
        return self.dir / sid / 'carousel'

    def carousel_list(self, sid: str) -> List[dict]:
        d = self.carousel_dir(sid)
        if not d.is_dir():
            return []
        return [{'name': p.name, 'size': p.stat().st_size} for p in sorted(d.iterdir())
                if p.suffix.lower() in IMAGE_EXT and not p.name.startswith('.')]

    def carousel_add(self, sid: str, name: str, data: bytes) -> str:
        if len(self.carousel_list(sid)) >= MAX_CAROUSEL:
            raise NowPlayingError(f'At most {MAX_CAROUSEL} carousel slides.')
        if len(data) > MAX_ASSET:
            raise NowPlayingError('Slides are at most 4 MB.')
        base = re.sub(r'[^A-Za-z0-9_-]+', '-', Path(name).stem).strip('-')[:40] or 'slide'
        try:
            out, ext = R.fit_slide(data, self.get(sid)['slides']['budget'])
        except R.RenderError as e:
            raise NowPlayingError(str(e))
        d = self.carousel_dir(sid)
        n, i = f'{base}.{ext}', 2
        while (d / n).exists():
            n, i = f'{base}-{i}.{ext}', i + 1
        _write(d / n, out)
        self._carousel.pop(sid, None)
        return n

    def carousel_remove(self, sid: str, name: str):
        d = self.carousel_dir(sid)
        p = d / os.path.basename(name)
        if p.parent != d or not p.is_file():
            raise NowPlayingError('Not found.')
        p.unlink()
        self._carousel.pop(sid, None)

    def carousel_slides(self, sid: str, budget: int) -> List[dict]:
        items = self.carousel_list(sid)
        sig = (budget, tuple((i['name'], i['size']) for i in items))
        hit = self._carousel.get(sid)
        if hit and hit[0] == sig:
            return hit[1]
        out = []
        for i in items:
            try:
                data, ext = R.fit_slide((self.carousel_dir(sid) / i['name']).read_bytes(), budget)
                out.append({'data': data, 'ext': ext, 'size': len(data), 'title': f'carousel: {i["name"]}'})
            except (OSError, R.RenderError):
                continue
        self._carousel[sid] = (sig, out)
        return out

    def _invalidate(self, sid: str):
        run = self.runs.get(sid)
        if run:
            with run.lock:
                run.cache.clear()

    def cover(self, track: Optional[dict], itunes: bool) -> Optional[bytes]:
        if not track:
            return None
        url = track.get('art')
        if not url and itunes and track.get('artist') and track.get('title'):
            url = self._itunes(track['artist'], track['title'])
        if not url:
            return None
        if url in self._covers:
            return self._covers[url]
        try:
            data = S.fetch(url, {}, 4 * 1024 * 1024, 'image/*')
        except S.SourceError:
            data = None
        self._covers[url] = data
        while len(self._covers) > 30:
            self._covers.popitem(last=False)
        return data

    def _itunes(self, artist: str, title: str) -> Optional[str]:
        q = urllib.parse.urlencode({'term': f'{artist} {title}', 'entity': 'song', 'limit': 1})
        try:
            data = json.loads(S.fetch(f'https://itunes.apple.com/search?{q}', {}, 256 * 1024))
            res = (data.get('results') or [{}])[0]
            art = res.get('artworkUrl100') or ''
            return art.replace('100x100bb', '600x600bb') if art.startswith('https://') else None
        except (S.SourceError, ValueError, AttributeError, IndexError):
            return None

    # ------------------------------------------------------------------------------------ stations
    def station_info(self, st: dict, label_ins: Optional[int] = None) -> dict:
        enc = st.get('encoder') or {}
        mot = enc.get('mot_dir')
        np_dir = str(Path(mot) / 'np-slides') if mot else None
        cur_dir = (enc.get('slide_dir') or '').rstrip('/')
        ready = bool(np_dir and st.get('pad_program') and cur_dir == np_dir and enc.get('sleep') == 0 and enc.get('erase'))
        return {'label': st.get('label'), 'shortlabel': st.get('shortlabel'), 'encoder': enc,
                'dls_file': (enc.get('dls_files') or [None])[0], 'np_dir': np_dir, 'slide_dir': enc.get('slide_dir'),
                'ready': ready, 'pad_program': st.get('pad_program'), 'mot_dir': mot,
                'label_ins': parse_label_ins(enc.get('label_ins'))}

    def _refresh(self, now: float):
        if now < self._info_due:
            return
        self._info_due = now + 5
        try:
            live = self.ws.live()
            stations = {s['id']: s for s in live.stations()}
        except Exception:
            return
        for sid, run in list(self.runs.items()):
            st = stations.get(sid)
            if st is None:
                run.info = {}
                run.error = 'this station is not in the running mux'
                continue
            run.info = self.station_info(st)
            enc = run.info['encoder']
            run.timing = Timing(enc.get('codec'), enc.get('rate'), enc.get('pad'), run.info['label_ins'])

    # ------------------------------------------------------------------------------------ running
    def spawn(self, fn, *args):
        if not self.realtime:
            fn(*args)
            return
        threading.Thread(target=fn, args=args, daemon=True, name='nowplaying').start()

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name='nowplaying', daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.wait(0.25):
            try:
                self.tick(time.time())
            except Exception:
                pass

    def tick(self, now: float):
        confs = self.configs()
        with self.lock:
            for sid in list(self.runs):
                if not (confs.get(sid) or {}).get('enabled'):
                    self.runs.pop(sid, None)
            new = False
            for sid, c in confs.items():
                if c.get('enabled') and sid not in self.runs:
                    run = Run(self, sid)
                    run.conf = _merge(DEFAULTS, c)
                    self.runs[sid] = run
                    new = True
            if new:
                self._info_due = 0
        self._refresh(now)
        for run in list(self.runs.values()):
            if run.info:
                run.tick(now)

    def status(self, sid: str, now: Optional[float] = None) -> Optional[dict]:
        run = self.runs.get(sid)
        return run.status(now or time.time()) if run else None

    def url_slide(self, sid: str) -> Optional[dict]:
        run = self.runs.get(sid)
        return run.url_slide if run else None


def parse_label_ins(v) -> Optional[int]:
    try:
        return int(v) if v not in (None, '') else None
    except (TypeError, ValueError):
        return None
