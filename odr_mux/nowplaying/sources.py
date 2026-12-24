"""Now-playing inputs: ask a playout system what is on air and turn the answer into one record.

Every input gives the same shape (plain dicts):

    {'current': Track | None,       # None: nothing playing (stopped, off air, between items)
     'upcoming': Track | None,      # the next *song* (jingles, ads... skipped)
     'presenter': str,              # a live presenter the source reports
     'via': str,                    # for the log: how the playing item was found
     'unsure': str,                 # set when the answer looks caught between two songs
     'key': str}                    # what the countdown is keyed on (the item's identity)

    Track: {'title', 'artist', 'album', 'year', 'genre', 'isrc', 'category', 'remaining', 'duration',
            'art', 'starts_at', 'remote'}

``remaining`` counts to the segue (when the next item starts), not the end of the file.
Parsers never decide what goes on air: they report ``category`` and the station's music rule decides.

The parsers are pure (answer in, record out), so real answers can be tested without a studio;
``poll()`` does the fetching.
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import PurePosixPath, PureWindowsPath
from typing import Callable, Optional

KINDS = {
    'mairlist': 'mAirList',
    'mremotelist': 'mRemoteList',
    'azuracast': 'AzuraCast',
    'radioboss': 'RadioBOSS',
    'json': 'Custom JSON',
    'stream': "The station's own stream (ICY title)",
}
DEFAULT_SKIP = {
    'mairlist': ['Jingle', 'Commercial', 'Advert', 'Advertising', 'Promo', 'Sweeper'],
    'mremotelist': ['Jingle', 'Commercial', 'Advert', 'Advertising', 'Promo', 'Sweeper'],
    'azuracast': ['jingle', 'jingles', 'id', 'ids', 'sweeper', 'sweepers', 'promo', 'promos', 'advert',
                  'adverts', 'commercial', 'commercials', 'station id'],
    'radioboss': [],
    'json': [],
    'stream': [],
}
DEFAULT_MUSIC = {'mairlist': ['music'], 'mremotelist': ['music'], 'azuracast': ['music'],
                 'radioboss': ['music'], 'json': [], 'stream': []}

TIMEOUT = 8.0
MAX_BYTES = 4 * 1024 * 1024
MAX_BYTES_PLAYLIST = 16 * 1024 * 1024
MAX_TEXT = 200


class SourceError(Exception):
    pass


# ---------------------------------------------------------------------------------------------- cleaning
_CTRL = re.compile(r'[\x00-\x1f\x7f]')
_MOJIBAKE = re.compile('[\u00c2\u00c3\u00c5\u00e2][\u0080-\u00bf\u2018-\u203a\u20ac\u0152\u0153\u0160\u0161\u017d\u017e\u0178\u0192\u02c6\u02dc]')


def fix_mojibake(s: str) -> str:
    """Repair UTF-8 that was read as Latin-1 / Windows-1252 ("BeyoncÃ©" -> "Beyoncé")."""
    if not s or not _MOJIBAKE.search(s):
        return s
    for enc in ('cp1252', 'latin-1'):
        try:
            return s.encode(enc).decode('utf-8')
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    return s


def clean(v, limit: int = MAX_TEXT) -> str:
    if v is None or isinstance(v, (dict, list, bool)):
        return ''
    s = fix_mojibake(str(v))
    s = ' '.join(_CTRL.sub(' ', s).split())
    return s[:limit]


def artists(v, sep: str = ' / ') -> str:
    """A ``;`` separates several artists; a comma never does (band names have commas)."""
    s = clean(v, 400)
    if ';' not in s:
        return s[:MAX_TEXT]
    return sep.join(a.strip() for a in s.split(';') if a.strip())[:MAX_TEXT]


def year_of(v) -> str:
    m = re.search(r'\b(\d{4})\b', clean(v))
    return m.group(1) if m else ''


def art_url(v) -> str:
    s = clean(v, 2000)
    return s if re.match(r'^https?://\S+$', s, re.I) else ''


def num(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    m = re.fullmatch(r'(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)', s)      # h:mm:ss / m:ss
    if m:
        return int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    try:
        return float(s.replace(',', '.'))
    except ValueError:
        return None


def track(title='', artist='', **kw) -> dict:
    t = {'title': clean(title), 'artist': clean(artist)}
    for k in ('album', 'genre', 'category', 'starts_at'):
        if kw.get(k):
            t[k] = clean(kw[k])
    if kw.get('year'):
        t['year'] = year_of(kw['year'])
    if kw.get('isrc'):
        t['isrc'] = re.sub(r'[^A-Za-z0-9]', '', str(kw['isrc'])).upper()[:12]
    if kw.get('art'):
        a = art_url(kw['art'])
        if a:
            t['art'] = a
    for k in ('remaining', 'duration'):
        v = kw.get(k)
        t[k] = None if v is None else round(max(0.0, float(v)), 2)
    if kw.get('remote'):
        t['remote'] = True
    return t


def split_text(text: str):
    """'Artist - Title' split at the first ' - '; (artist, title)."""
    text = clean(text)
    if ' - ' in text:
        a, t = text.split(' - ', 1)
        return a.strip(), t.strip()
    return '', text


def _add_gap(gap: Optional[float], length: Optional[float]) -> Optional[float]:
    """Time taken by items played before the next song (jingles, ads); None once one has no known length."""
    if gap is None or not length or length <= 0:
        return None
    return gap + length


def _skipped(category: str, skip) -> bool:
    c = (category or '').strip().lower()
    return bool(c) and c in {s.strip().lower() for s in skip or []}


def _path(obj, path: str):
    """Follow ``a.b.0.c`` / ``a.b[0].c``; None when anything is missing."""
    cur = obj
    for tok in re.findall(r'[^.\[\]]+', path or ''):
        if isinstance(cur, list):
            try:
                cur = cur[int(tok)]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            if tok not in cur:
                return None
            cur = cur[tok]
        else:
            return None
    return cur


def record(current=None, upcoming=None, **kw) -> dict:
    r = {'current': current, 'upcoming': upcoming}
    for k in ('presenter', 'via', 'unsure', 'key'):
        if kw.get(k):
            r[k] = kw[k] if k == 'key' else clean(kw[k])
    return r


# ---------------------------------------------------------------------------------------------- mAirList
def parse_mairlist(data, conf: dict) -> dict:
    items = data.get('Items') if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise SourceError('No "Items" list in the answer: use the /playlist/0/content address.')
    sep = conf.get('separator') or ' / '
    skip = conf.get('skip') if conf.get('skip') is not None else DEFAULT_SKIP['mairlist']
    playing = [i for i, it in enumerate(items) if isinstance(it, dict) and str(it.get('State', '')).lower() == 'playing']
    if not playing:
        return record(None, None, via='nothing is playing')
    idx = playing[-1]                           # during a segue the later one is taking over

    def mk(it, with_remaining):
        at = it.get('Attributes') or {}
        art = it.get('Artist') or at.get('ALBUMARTIST') or at.get('ARTISTS') or ''
        rem = None
        if with_remaining:
            mk_ = it.get('Markers') or {}
            end = next((x for x in (num(it.get('PlaybackEnd')), num(mk_.get('FadeOut')), num(mk_.get('CueOut')),
                                    num(it.get('Duration'))) if x), None)
            pos = num(it.get('PlaybackPosition'))
            if end is not None and pos is not None:
                rem = max(0.0, end - pos)
        return track(it.get('Title'), artists(art, sep), album=at.get('Album'),
                     year=at.get('Date') or at.get('Datum'), genre=at.get('Genre'), isrc=at.get('ISRC'),
                     category=it.get('Type'), remaining=rem, duration=num(it.get('Duration')),
                     starts_at=None if with_remaining else it.get('Time'))
    it = items[idx]
    cur = mk(it, True)
    nxt, gap = None, 0.0
    for later in items[idx + 1:]:
        if not isinstance(later, dict):
            continue
        if not _skipped(later.get('Type'), skip) and later.get('Title'):
            nxt = mk(later, False)
            nxt['gap'] = gap
            break
        gap = _add_gap(gap, num(later.get('Duration')))
    key = '|'.join(str(it.get(k, '')) for k in ('ID', 'Time', 'Title'))
    return record(cur, nxt, via=f'item {idx + 1} is playing', key=key)


# ---------------------------------------------------------------------------------------------- mRemoteList
def _mrl_len(it: dict) -> Optional[float]:
    m = it.get('Markers') or {}
    end = next((x for x in (num(m.get('FadeOut')), num(m.get('CueOut')), num(it.get('Duration'))) if x), None)
    if end is None:
        return None
    return end - (num(m.get('CueIn')) or 0.0)


def _base_name(path: str) -> str:
    p = PureWindowsPath(path) if '\\' in path else PurePosixPath(path)
    name = p.name
    return name.rsplit('.', 1)[0] if '.' in name else name


def parse_mremotelist(data, conf: dict) -> dict:
    if not isinstance(data, dict):
        raise SourceError('The answer is not a JSON object.')
    sep = conf.get('separator') or ' / '
    skip = conf.get('skip') if conf.get('skip') is not None else DEFAULT_SKIP['mremotelist']
    want = (conf.get('station') or '').strip()
    channels = [c for c in data.get('OnAir') or [] if isinstance(c, dict)]
    top = False
    if want.lower() == 'main' or (not want and not channels):
        ch, top = data, True
    elif want:
        ch = next((c for c in channels if want.lower() in (str(c.get('Channel', '')).lower(), str(c.get('Name', '')).lower())), None)
        if ch is None:
            raise SourceError(f'No channel "{want}" in the answer (there are: '
                              f'{", ".join(str(c.get("Name") or c.get("Channel")) for c in channels) or "none"}).')
        if ch.get('Running') is False:
            return record(None, None, via=f'channel {want} is not running')
    else:
        ch = next((c for c in channels if c.get('Running') is not False), None)
        if ch is None:
            return record(None, None, via='no channel is running')
    items = [i for i in ch.get('Items') or [] if isinstance(i, dict)]
    timing = ch.get('Timing') or {}
    if not items:
        return record(None, None, via='no items')
    length = num(timing.get('Length'))
    song_id = (ch.get('Song') or {}).get('ID') if not top else None
    idx, via = None, ''
    if song_id is not None:
        idx = next((i for i, it in enumerate(items) if str(it.get('ID')) == str(song_id)), None)
        via = 'its ID' if idx is not None else ''
    if idx is None and length is not None:
        idx = next((i for i, it in enumerate(items) if _mrl_len(it) is not None and abs(_mrl_len(it) - length) <= 0.05), None)
        via = 'its length' if idx is not None else ''
    if idx is None and top:
        rt = clean((data.get('Rds') or {}).get('RT'))
        if rt:
            idx = next((i for i, it in enumerate(items) if f'{clean(it.get("Artist"))} - {clean(it.get("Title"))}' == rt), None)
            via = 'the RadioText' if idx is not None else ''
    matched = idx is not None
    if idx is None:
        idx = 1 if len(items) >= 3 else 0
        via = 'its place in the list'
    unsure = ''
    if not matched:
        unsure = 'nothing matched the playing item'
    elif len(items) == 3 and idx != 1:
        unsure = 'the matched item is not the middle one'
    elif not top and length is not None and song_id is not None:
        own = _mrl_len(items[idx])
        if own is not None and abs(own - length) > 0.5:
            unsure = "the channel's length does not match its song"
    it = items[idx]
    rem = num(timing.get('Remaining'))
    if rem is not None and length is not None:
        m = it.get('Markers') or {}
        nxt_at = num(m.get('StartNext')) or num(m.get('FadeOut'))
        if nxt_at is not None:
            early = (num(m.get('CueIn')) or 0.0) + length - nxt_at
            if 0.05 < early < 30:
                rem -= early
        rem = max(0.0, rem)

    def mk(x, remaining=None):
        at = x.get('Attributes') or {}
        artist = artists(x.get('Artist') or at.get('ALBUMARTIST') or '', sep)
        fn = str(x.get('Filename') or '')
        base = _base_name(fn) if fn and '://' not in fn else ''
        if base and ' - ' in base:
            fa, ft = base.split(' - ', 1)
            if ';' in fa and clean(ft).lower() == clean(x.get('Title')).lower() and \
                    clean(x.get('Artist')).lower() in [a.strip().lower() for a in fa.split(';')]:
                artist = artists(fa, sep)
        return track(x.get('Title'), artist, album=at.get('Album'), year=at.get('Date'), genre=at.get('Genre'),
                     isrc=at.get('ISRC'), category=x.get('Type'), remaining=remaining,
                     duration=num(x.get('Duration')), remote=bool(re.match(r'^https?://', fn, re.I)))
    cur = mk(it, rem)
    nxt, gap = None, 0.0
    for later in items[idx + 1:]:
        if str(later.get('ID')) == str(it.get('ID')):
            continue
        if not _skipped(later.get('Type'), skip) and later.get('Title'):
            nxt = mk(later)
            nxt['gap'] = gap
            break
        gap = _add_gap(gap, _mrl_len(later))
    return record(cur, nxt, via=f'found by {via}', unsure=unsure, key=f'{timing.get("Start", "")}|{it.get("ID", "")}')


# ---------------------------------------------------------------------------------------------- AzuraCast
def parse_azuracast(data, conf: dict) -> dict:
    want = (conf.get('station') or '').strip().lower()
    if isinstance(data, list):
        st = [d for d in data if isinstance(d, dict)]
        if want:
            pick = next((d for d in st if want in (str((d.get('station') or {}).get(k, '')).lower()
                                                   for k in ('shortcode', 'name', 'id'))), None)
            if pick is None:
                raise SourceError(f'No station "{conf.get("station")}" in the answer.')
            data = pick
        elif len(st) == 1:
            data = st[0]
        else:
            raise SourceError('This address lists several stations: set the station short name.')
    if not isinstance(data, dict) or 'now_playing' not in data:
        raise SourceError('Not an AzuraCast now-playing answer (no "now_playing").')
    sep = conf.get('separator') or ' / '
    skip = conf.get('skip') if conf.get('skip') is not None else DEFAULT_SKIP['azuracast']
    music_pl = [p.strip().lower() for p in conf.get('music_playlists') or [] if p.strip()]
    live = data.get('live') or {}
    presenter = clean(live.get('streamer_name')) if live.get('is_live') else ''

    def category(playlist):
        pl = clean(playlist)
        if _skipped(pl, skip):
            return pl
        if music_pl:
            return 'music' if pl.lower() in music_pl else (pl or 'other')
        return 'music'

    def mk(entry, now_entry):
        song = (entry or {}).get('song') or {}
        title, artist = clean(song.get('title')), clean(song.get('artist'))
        if not title and not artist:
            artist, title = split_text(song.get('text') or '')
        playlist = (entry or {}).get('playlist') or ''
        if conf.get('swap_outside') and not clean(playlist) and artist and title:
            artist, title = title, artist
        rem = dur = None
        if now_entry:
            dur = num(entry.get('duration'))
            if dur is not None and dur > 0:
                rem = num(entry.get('remaining'))
                if rem is None:
                    rem = dur - (num(entry.get('elapsed')) or 0)
            else:
                dur = None
        return track(title, artists(artist, sep), album=song.get('album'), genre=song.get('genre'),
                     isrc=song.get('isrc'), art=song.get('art'), category=category(playlist),
                     remaining=rem, duration=dur)
    np_ = data.get('now_playing') or {}
    if data.get('is_online') is False or not np_.get('song'):
        return record(None, None, presenter=presenter, via='off air' if data.get('is_online') is False else 'no song')
    cur = mk(np_, True)
    nxt = mk(data.get('playing_next'), False) if (data.get('playing_next') or {}).get('song') else None
    key = str(np_.get('sh_id') or np_.get('played_at') or (np_.get('song') or {}).get('id') or '')
    return record(cur, nxt, presenter=presenter, via=f'playlist {clean(np_.get("playlist")) or "(none)"}', key=key)


# ---------------------------------------------------------------------------------------------- RadioBOSS
RB_FT = ['reserve', 'general', 'commercial', 'station id', 'time announcement', 'network stream', 'command',
         'text to speech', 'teaser', 'comment']
RB_BUILTIN = [('commercial', 'commercial'), ('stationid', 'station id'), ('saytime', 'time announcement'),
              ('://', 'network stream'), ('.command', 'command'), ('tts=', 'text to speech'),
              ('teaser=', 'teaser'), ('.comment', 'comment')]
RB_FOLDERS = ['jingle', 'sweeper', 'advert', 'commercial', 'promo', 'ident', 'station id', 'bed', 'liner']


def rb_xml(text: str):
    t = (text or '').lstrip('\ufeff').lstrip()
    if not t.startswith('<'):
        raise SourceError('RadioBOSS refused the request: check the API password.')
    try:
        return ET.fromstring(t)
    except ET.ParseError as e:
        raise SourceError(f'RadioBOSS sent XML that cannot be read: {e}')


def rb_category(filename: str, tag: Optional[str], ft_idx=None) -> str:
    fn = (filename or '').lower()
    for src in ((tag or '').lower(), fn):
        if not src:
            continue
        for needle, cat in RB_BUILTIN:
            if needle in src:
                return cat
    if tag and tag.strip() and tag.strip().lower() != 'music':
        return clean(tag)
    i = None
    try:
        i = int(ft_idx) if ft_idx not in (None, '') else None
    except ValueError:
        pass
    if i is not None and 0 <= i < len(RB_FT) and i != 1:
        return RB_FT[i]
    folders = re.split(r'[\\/]', fn)[:-1]
    for f in folders:
        if any(w in f for w in RB_FOLDERS):
            return f
    return 'music'


def _is_stream(fn: str) -> bool:
    return not fn or '://' in fn


def parse_radioboss(info_xml: str, playlist_xml: Optional[str], conf: dict,
                    tag_of: Callable[[str], Optional[str]] = lambda fn: None) -> dict:
    root = rb_xml(info_xml)
    sep = conf.get('separator') or ' / '
    pb = root.find('Playback')
    state = (pb.get('state') if pb is not None else '') or ''
    if state.lower() in ('', 'stop', 'stopped', 'pause', 'paused'):
        return record(None, None, via=f'RadioBOSS is {state or "stopped"}')
    cur_el = root.find('CurrentTrack/TRACK')
    if cur_el is None:
        return record(None, None, via='no current track')

    def fields(el):
        fn = el.get('FILENAME') or ''
        title, artist = el.get('TITLE') or '', el.get('ARTIST') or ''
        if _is_stream(fn) and not title and not artist:
            artist, title = split_text(el.get('CASTTITLE') or '')
        return fn, title, artist

    fn, title, artist = fields(cur_el)
    pos, ln = num(pb.get('pos')), num(pb.get('len'))
    rem = None
    if pos is not None and ln:
        end = ln
        outro = num(cur_el.get('OUTRO'))
        if conf.get('use_crossfade', True) and outro and outro * 1000 < ln:
            end = outro * 1000
        rem = max(0.0, (end - pos) / 1000)
    cat = rb_category(fn, None if _is_stream(fn) else tag_of(fn), cur_el.get('FT_IDX'))
    cur = track(title, artists(artist, sep), album=cur_el.get('ALBUM'), year=cur_el.get('YEAR'),
                genre=cur_el.get('GENRE'), category=cat, remaining=rem,
                duration=ln / 1000 if ln else num(cur_el.get('DURATION')), remote='://' in fn)
    nxt = None
    if playlist_xml:
        items = rb_xml(playlist_xml).findall('.//TRACK')
        ppos = pb.get('playlistpos')
        here = next((i for i, it in enumerate(items) if it.get('INDEX') == ppos and it.get('FILENAME') == fn), None)
        if here is None:
            here = next((i for i, it in enumerate(items) if it.get('FILENAME') == fn), None)
        if here is not None:
            wrap = (root.find('Options') is not None and root.find('Options').get('repeat_list') == '1')
            gap = 0.0
            for k in range(1, 9):
                j = here + k
                if j >= len(items):
                    if not wrap:
                        break
                    j %= len(items)
                    if j == here:
                        break
                it = items[j]
                ifn, ititle, iartist = fields(it)
                if not ititle or not iartist or \
                        rb_category(ifn, None if _is_stream(ifn) else tag_of(ifn), it.get('FT_IDX')) != 'music':
                    gap = _add_gap(gap, num(it.get('DURATION')))
                    continue
                nxt = track(ititle, artists(iartist, sep), album=it.get('ALBUM'), category='music',
                            starts_at=it.get('STARTTIME'))
                nxt['gap'] = gap
                break
    if nxt is None and not playlist_xml:
        ne = root.find('NextTrack/TRACK')
        if ne is not None:
            nfn, nt, na = fields(ne)
            if nt and na:
                nxt = track(nt, artists(na, sep), album=ne.get('ALBUM'),
                            category=rb_category(nfn, None if _is_stream(nfn) else tag_of(nfn), ne.get('FT_IDX')))
                if nxt['category'] != 'music':
                    nxt = None
    return record(cur, nxt, via=f'playlist position {pb.get("playlistpos")}', key=f'{fn}|{pb.get("playlistpos")}')


def rb_tag_from_xml(text: str) -> Optional[str]:
    try:
        root = rb_xml(text)
    except SourceError:
        return None
    for el in root.iter():
        for k, v in el.attrib.items():
            if k.lower() == 'typeidentifier':
                return v
        if el.tag.lower() == 'typeidentifier' and el.text:
            return el.text
    return None


# ---------------------------------------------------------------------------------------------- custom JSON
JSON_FIELDS = ['artist', 'title', 'text', 'album', 'year', 'genre', 'isrc', 'category', 'remaining', 'duration',
               'elapsed', 'art', 'nextArtist', 'nextTitle', 'nextText']


def parse_json(data, conf: dict) -> dict:
    f = conf.get('fields') or {}
    if not (f.get('title') or f.get('text')):
        raise SourceError('Set the path of the title (or of an "Artist - Title" text).')
    sep = conf.get('separator') or ' / '
    g = {k: (_path(data, f[k]) if f.get(k) else None) for k in JSON_FIELDS}
    title, artist = clean(g['title']), clean(g['artist'])
    if not title and g['text'] is not None:
        a, title = split_text(g['text'])
        artist = artist or a
    if not title and not artist:
        return record(None, None, via='no title in the answer')
    rem = num(g['remaining'])
    dur = num(g['duration'])
    if rem is None and dur is not None and num(g['elapsed']) is not None:
        rem = max(0.0, dur - num(g['elapsed']))
    cur = track(title, artists(artist, sep), album=g['album'], year=g['year'], genre=g['genre'], isrc=g['isrc'],
                category=g['category'], remaining=rem, duration=dur, art=g['art'])
    nxt = None
    nt, na = clean(g['nextTitle']), clean(g['nextArtist'])
    if not nt and g['nextText'] is not None:
        a, nt = split_text(g['nextText'])
        na = na or a
    if nt:
        nxt = track(nt, artists(na, sep))
    return record(cur, nxt, via='custom JSON', key=f'{artist}|{title}')


# ---------------------------------------------------------------------------------------------- stream title
def parse_icy(text: str, conf: dict, tagged: Optional[dict] = None) -> dict:
    """A stream's now-playing text ("Artist - Title" or "Title - Artist", as set), or a DLS file
    odr-audioenc wrote with --write-icy-text-dl-plus (its artist/title tags are used when present)."""
    sep = conf.get('separator') or ' / '
    if tagged and (tagged.get('title') or tagged.get('artist')):
        return record(track(tagged.get('title'), artists(tagged.get('artist'), sep), category='music'), None,
                      via='the stream title (tagged)', key=f'{tagged.get("artist")}|{tagged.get("title")}')
    text = clean(text, 400)
    if not text:
        return record(None, None, via='the stream has no title')
    split = conf.get('split') or ' - '
    if split in text:
        a, b = (x.strip() for x in text.split(split, 1))
        artist, title = (b, a) if conf.get('order') == 'title_artist' else (a, b)
        cur = track(title, artists(artist, sep), category='music')
    else:
        # not "artist - title": a show name or a slogan, shown as it is but not as a song
        cur = track(text, '', category='text')
    return record(cur, None, via='the stream title', key=text)


ICY_TITLE = re.compile(rb"StreamTitle='(.*?)';", re.S)


def read_icy(url: str, timeout: float = TIMEOUT) -> str:
    """Read one metadata block from an Icecast/Shoutcast stream."""
    if not re.match(r'^https?://\S+$', url or '', re.I):
        raise SourceError('The stream address must start with http:// or https:// to read its title.')
    req = urllib.request.Request(url, headers={'User-Agent': 'odr-mux-manager', 'Icy-MetaData': '1'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            metaint = int(r.headers.get('icy-metaint') or 0)
            if metaint <= 0 or metaint > 1_000_000:
                raise SourceError('the stream sends no ICY titles (no icy-metaint)')
            left = metaint
            while left:
                chunk = r.read(min(left, 65536))
                if not chunk:
                    raise SourceError('the stream ended')
                left -= len(chunk)
            n = r.read(1)
            if not n:
                raise SourceError('the stream ended')
            meta = r.read(n[0] * 16)
    except urllib.error.HTTPError as e:
        raise SourceError(f'HTTP {e.code} from the stream')
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise SourceError(f'cannot read the stream: {getattr(e, "reason", e)}')
    m = ICY_TITLE.search(meta)
    if not m:
        return ''
    raw = m.group(1)
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('latin-1')


# ---------------------------------------------------------------------------------------------- fetching
def fetch(url: str, conf: dict, limit: int = MAX_BYTES, accept: str = '*/*', timeout: float = TIMEOUT) -> bytes:
    if not re.match(r'^https?://\S+$', url or '', re.I):
        raise SourceError('The address must start with http:// or https://')
    headers = {'User-Agent': 'odr-mux-manager', 'Accept': accept}
    if conf.get('username') or conf.get('password'):
        tok = base64.b64encode(f'{conf.get("username") or ""}:{conf.get("password") or ""}'.encode()).decode()
        headers['Authorization'] = 'Basic ' + tok
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
            if r.status != 200:
                raise SourceError(f'HTTP {r.status}')
            data = r.read(limit + 1)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise SourceError(f'login refused (HTTP {e.code}): check the user name and password')
        raise SourceError(f'HTTP {e.code}')
    except (urllib.error.URLError, OSError) as e:
        raise SourceError(f'cannot reach it: {getattr(e, "reason", e)}')
    if len(data) > limit:
        raise SourceError(f'the answer is bigger than {limit // (1024 * 1024)} MB')
    return data


def fetch_json(url: str, conf: dict, limit: int = MAX_BYTES):
    data = fetch(url, conf, limit, 'application/json')
    try:
        return json.loads(data.decode('utf-8-sig'))
    except ValueError as e:
        raise SourceError(f'not JSON: {e}')


def _rb_url(base: str, password: str, action: str, **extra) -> str:
    u = urllib.parse.urlsplit(base if '://' in base else 'http://' + base)
    netloc = u.netloc if u.port else f'{u.hostname}:9001'
    q = urllib.parse.urlencode({'pass': password or '', 'action': action, **extra})
    return urllib.parse.urlunsplit((u.scheme, netloc, u.path or '/', q, ''))


class TagCache:
    """RadioBOSS ``readtag`` answers carry the artwork (tens of kB): one read per file per 10 minutes."""

    def __init__(self, ttl: float = 600):
        self.ttl, self.items, self.lock = ttl, {}, threading.Lock()

    def get(self, fn: str, load: Callable[[str], Optional[str]]) -> Optional[str]:
        now = time.time()
        with self.lock:
            hit = self.items.get(fn)
            if hit and hit[0] > now:
                return hit[1]
        try:
            v = load(fn)
        except SourceError:
            v = None
        with self.lock:
            if len(self.items) > 2000:
                self.items.clear()
            self.items[fn] = (now + self.ttl, v)
        return v


def poll(conf: dict, tags: Optional[TagCache] = None) -> dict:
    """Ask the source once. Raises SourceError."""
    kind, url = conf.get('kind'), (conf.get('url') or '').strip()
    if kind not in KINDS:
        raise SourceError('Choose an input.')
    if not url and not (kind == 'stream' and conf.get('_icy_file')):
        raise SourceError('Enter the address of the input.' if kind != 'stream' else
                          "This station's encoder has no stream address to read a title from.")
    if kind == 'mairlist':
        return parse_mairlist(fetch_json(url, conf, MAX_BYTES_PLAYLIST), conf)
    if kind == 'mremotelist':
        return parse_mremotelist(fetch_json(url, conf, MAX_BYTES_PLAYLIST), conf)
    if kind == 'azuracast':
        return parse_azuracast(fetch_json(url, conf), conf)
    if kind == 'json':
        return parse_json(fetch_json(url, conf), conf)
    if kind == 'stream':
        icy_file = conf.get('_icy_file')
        if icy_file and not conf.get('url_override'):
            from ..monitor import read_dls
            d = read_dls(icy_file)
            if d is None:
                raise SourceError(f'cannot read {icy_file} (odr-audioenc writes it once the stream sends a title)')
            return parse_icy(d.get('text') or '', conf, d)
        return parse_icy(read_icy(url), conf)
    # RadioBOSS: password in the query, never in a header
    pw = conf.get('password') or ''
    noauth = {}
    info = fetch(_rb_url(url, pw, 'playbackinfo'), noauth).decode('utf-8-sig', 'replace')
    try:
        pl = fetch(_rb_url(url, pw, 'getplaylist2'), noauth, MAX_BYTES_PLAYLIST).decode('utf-8-sig', 'replace')
        rb_xml(pl)
    except SourceError:
        pl = None
    tags = tags or TagCache()

    def tag_of(fn):
        return tags.get(fn, lambda f: rb_tag_from_xml(
            fetch(_rb_url(url, pw, 'readtag', fn=f), noauth).decode('utf-8-sig', 'replace')))
    return parse_radioboss(info, pl, conf, tag_of)
