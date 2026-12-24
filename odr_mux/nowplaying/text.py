"""DLS / DL Plus text from templates.

A template such as ``{artist} - {title}`` or ``"{Title}"[ by {Artist}]``:

* ``{title}`` / ``{Title}`` leave the value as it is; ``{TITLE}`` writes it in capitals.
* ``[ ... ]`` is an optional group: dropped, literal text and all, when none of its placeholders has a
  value (so a jingle gives no dangling " by ").
* ``<tagN>...</tagN>`` tags everything inside as DL Plus content type N (1-63).

Rendering gives runs (pieces of text, each maybe belonging to a field), not a string: DL Plus tags are
offsets into the final text, so they are worked out at the very end, after cleaning and cutting.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

# DL Plus content types (ETSI TS 102 980, table 1; the same numbers as RT+). Negative: no content type,
# never tagged.
FIELDS: Dict[str, int] = {
    'title': 1, 'album': 2, 'tracknumber': 3, 'artist': 4, 'composition': 5, 'composer': 8, 'band': 9,
    'comment': 10, 'genre': 11, 'news': 12, 'weather': 25, 'traffic': 26, 'url': 29, 'other': 30,
    'station_short': 31, 'station': 32, 'programme': 33, 'programme_next': 34, 'presenter': 36,
    'homepage': 39, 'phone': 41, 'sms': 44, 'email': 46,
    'year': -1, 'isrc': -2, 'next_song': -5, 'next_title': -6, 'next_artist': -7, 'date': -8, 'time': -9,
}
ALIASES = {'song': 'title', 'track': 'title', 'performer': 'artist', 'host': 'presenter', 'dj': 'presenter',
           'station_long': 'station', 'stationshort': 'station_short', 'short': 'station_short',
           'show': 'programme', 'program': 'programme', 'nextsong': 'next_song', 'upnext': 'next_song',
           'nexttitle': 'next_title', 'nextartist': 'next_artist', 'website': 'homepage', 'web': 'homepage'}
TAG_NAMES = {1: 'title', 2: 'album', 3: 'track number', 4: 'artist', 5: 'composition', 8: 'composer',
             9: 'band', 10: 'comment', 11: 'genre', 31: 'station (short)', 32: 'station', 33: 'programme',
             36: 'presenter'}
MAX_DLS = 128
MAX_TAGS = 4

TOKEN = re.compile(r'\[|\]|\{([A-Za-z_][A-Za-z0-9_]*)\}|<(/?)tag(\d{1,2})>', re.I)
Run = Tuple[str, Optional[int]]     # (text, field code or None)


class TemplateError(ValueError):
    pass


def field_of(name: str) -> Optional[int]:
    n = name.lower()
    n = ALIASES.get(n, n)
    return FIELDS.get(n)


def _case(name: str, value: str) -> str:
    return value.upper() if name == name.upper() and name != name.lower() else value


def render(template: str, values: Dict[str, str]) -> List[Run]:
    """Template + values (keyed by field name) -> runs. Raises TemplateError."""
    root: List[Run] = []
    stack = [[root, True]]
    tag: Optional[int] = None
    pos = 0

    def push(text, field=None):
        if field is None and ('{' in text or '}' in text):
            raise TemplateError('a { or } that is not part of a {placeholder}')
        if text:
            stack[-1][0].append((text, tag if tag is not None else field))
    for m in TOKEN.finditer(template or ''):
        push(template[pos:m.start()])
        pos = m.end()
        if m.group(3) is not None:
            code = int(m.group(3))
            if not 1 <= code <= 63:
                raise TemplateError(f'<tag{code}>: DL Plus content types go from 1 to 63')
            if m.group(2):
                if tag != code:
                    raise TemplateError(f'</tag{code}> without <tag{code}>' if tag is None else f'</tag{code}> closes <tag{tag}>')
                tag = None
            else:
                if tag is not None:
                    raise TemplateError(f'<tag{code}> inside <tag{tag}>: close the first one first')
                tag = code
        elif m.group(0) == '[':
            stack.append([[], False])
        elif m.group(0) == ']':
            if len(stack) == 1:
                raise TemplateError("unmatched ']' in the template")
            runs, ok = stack.pop()
            if ok:
                stack[-1][0].extend(runs)
        else:
            name = m.group(1)
            code = field_of(name)
            if code is None:
                raise TemplateError(f'unknown placeholder {{{name}}}')
            key = ALIASES.get(name.lower(), name.lower())
            v = ' '.join(str(values.get(key) or '').split())
            if v:
                push(_case(name, v), code)
                stack[-1][1] = True
    if len(stack) != 1:
        raise TemplateError("unmatched '[' in the template")
    if tag is not None:
        raise TemplateError(f'<tag{tag}> is never closed')
    push(template[pos:])
    return root


def problem(template: str) -> Optional[str]:
    try:
        render(template, {})
        return None
    except TemplateError as e:
        return str(e)


def width(s: str, unit: str) -> int:
    return len(s.encode('utf-8')) if unit == 'utf-8' else len(s)


def finish(runs: List[Run], unit: str = 'chars', limit: int = MAX_DLS) -> Tuple[str, List[Tuple[int, int, int]]]:
    """Clean and cut runs to the DLS limit. Returns (text, tags) with tags (content type, start, length)
    in ``unit`` (characters, or UTF-8 bytes when odr-padenc sends the text as it is)."""
    # collapse whitespace across runs and trim the ends
    out: List[List] = []
    prev_space = True
    for text, field in runs:
        t = []
        for ch in text:
            if ch.isspace() or ord(ch) < 32:
                if prev_space:
                    continue
                ch, prev_space = ' ', True
            else:
                prev_space = False
            t.append(ch)
        if t:
            out.append([''.join(t), field])
    while out and out[-1][0].endswith(' '):
        out[-1][0] = out[-1][0].rstrip(' ')
        if not out[-1][0]:
            out.pop()
    # cut to the limit
    total, cut = 0, []
    for text, field in out:
        room = limit - total
        if room <= 0:
            break
        if width(text, unit) > room:
            s = ''
            for ch in text:
                if width(s + ch, unit) > room:
                    break
                s += ch
            text = s.rstrip()
            if text:
                cut.append([text, field])
            break
        cut.append([text, field])
        total += width(text, unit)
    text = ''.join(t for t, _ in cut)
    tags, pos = [], 0
    for t, field in cut:
        w = width(t, unit)
        if field is not None and field > 0 and t.strip():
            lead = width(t[:len(t) - len(t.lstrip())], unit)
            span_w = width(t.strip(), unit)
            if tags and tags[-1][0] == field and tags[-1][1] + tags[-1][2] == pos:
                tags[-1][2] += w
            else:
                tags.append([field, pos + lead, span_w])
        pos += w
    return text, [tuple(x) for x in tags[:MAX_TAGS]]


def dls_file(text: str, tags, dlplus: bool = True, toggle: int = 0, running: bool = True) -> str:
    """odr-padenc's DLS file: the parameters block (DL Plus) and the label."""
    if not dlplus:
        return text + '\n'
    lines = ['##### parameters { #####', 'DL_PLUS=1', f'DL_PLUS_ITEM_TOGGLE={1 if toggle else 0}',
             f'DL_PLUS_ITEM_RUNNING={1 if running else 0}']
    for code, start, length in tags:
        if length > 0:
            lines.append(f'DL_PLUS_TAG={code} {start} {length - 1}')
    lines.append('##### parameters } #####')
    return '\n'.join(lines) + '\n' + text + '\n'


def values_for(track: Optional[dict], nxt: Optional[dict], extra: Dict[str, str]) -> Dict[str, str]:
    v = dict(extra)
    t = track or {}
    for k in ('title', 'artist', 'album', 'year', 'genre', 'isrc'):
        if t.get(k):
            v[k] = t[k]
    if nxt:
        v['next_title'] = nxt.get('title') or ''
        v['next_artist'] = nxt.get('artist') or ''
        v['next_song'] = ' - '.join(x for x in (nxt.get('artist'), nxt.get('title')) if x)
    return v


def sample_values(extra: Dict[str, str]) -> Dict[str, str]:
    return {**extra, 'title': 'Song Title', 'artist': 'Artist Name', 'album': 'Album', 'year': '2024',
            'next_title': 'Next Song', 'next_artist': 'Next Artist', 'next_song': 'Next Artist - Next Song'}
