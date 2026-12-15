"""Dynamic PTY: poll a JSON API per station and set the station's programme type on air.

Each station can have a rule set, kept in ``<state_dir>/dynpty.json``:

    {"enabled": true, "url": "https://example.org/now.json", "path": "now.genre",
     "rules": [{"match": "news", "pty": 1}, {"match": "chart*", "pty": 10}],
     "numbers": false, "default": "config", "interval": 30}

* ``path``   where the value is in the JSON: ``now.genre``, ``items[0].type`` or ``items.0.type``
* ``rules``  first match wins; matching ignores case; ``*`` and ``?`` are wildcards; ``10-14`` is a
             number range when the value is a number
* ``numbers`` when no rule matches and the value is a number 0..31, use it as the PTY
* ``default`` what to do when nothing matches: ``config`` (the PTY in the mux file), ``keep`` (leave
             it) or a PTY number
* ``announce`` optional ``{"cluster": "news", "match": "news"}``: start that announcement cluster
             (``set news active 1``) when the value starts matching and stop it when it stops matching.
             Only the change is acted on, so a cluster started by hand is left alone.
* ``delay``  seconds (0..60) to wait before a change goes on air, for when the audio reaching the mux
             runs behind the JSON. The announcement uses odr-dabmux's own ``start_in``/``stop_in``
             timers; a PTY change is sent after the delay.

The PTY is set through the odr-dabmux remote control (``set <service> pty N``, with ``ptysd dynamic``),
so nothing restarts and the mux file is not changed. The manager re-checks the running value on every
poll, so it is put back after a restart of odr-dabmux too.
"""
from __future__ import annotations

import fnmatch
import json
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

from .config import atomic_write
from .infofile import parse_int
from .livectl import RemoteControl

# ETSI TS 101 756 table 12 (RDS / European PTY codes)
PTY_NAMES = ['None', 'News', 'Current Affairs', 'Information', 'Sport', 'Education', 'Drama', 'Culture',
             'Science', 'Varied', 'Pop Music', 'Rock Music', 'Easy Listening', 'Light Classical',
             'Serious Classical', 'Other Music', 'Weather', 'Finance', "Children's", 'Social Affairs',
             'Religion', 'Phone In', 'Travel', 'Leisure', 'Jazz Music', 'Country Music', 'National Music',
             'Oldies Music', 'Folk Music', 'Documentary', 'Alarm Test', 'Alarm']

MAX_BYTES = 256 * 1024
MIN_INTERVAL = 5
MAX_DELAY = 60
_PATH_TOKEN = re.compile(r'[^.\[\]]+|\[(\d+)\]')


class DynPtyError(ValueError):
    pass


def extract(obj, path: str):
    """Follow a dotted path (``a.b[0].c`` or ``a.b.0.c``) into parsed JSON."""
    path = (path or '').strip()
    if not path:
        return obj
    cur = obj
    for m in _PATH_TOKEN.finditer(path):
        tok = m.group(1) if m.group(1) is not None else m.group(0)
        if isinstance(cur, list):
            try:
                cur = cur[int(tok)]
            except (ValueError, IndexError):
                raise DynPtyError(f'"{tok}" is not an index of the list at "{path}"')
        elif isinstance(cur, dict):
            if tok not in cur:
                raise DynPtyError(f'"{tok}" not found (keys: {", ".join(list(cur)[:12])})')
            cur = cur[tok]
        else:
            raise DynPtyError(f'cannot look up "{tok}" in a {type(cur).__name__}')
    return cur


def _num(v) -> Optional[float]:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except ValueError:
        return None


def map_value(value, conf: dict):
    """Return (pty or None, reason)."""
    if isinstance(value, (dict, list)):
        raise DynPtyError('the path points at an object or list, not a single value')
    text = '' if value is None else str(value).strip()
    num = _num(value)
    for i, r in enumerate(conf.get('rules') or []):
        pat = str(r.get('match', '')).strip()
        if not pat:
            continue
        rng = re.fullmatch(r'(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)', pat)
        if rng and num is not None:
            if float(rng.group(1)) <= num <= float(rng.group(2)):
                return int(r['pty']), f'rule {i + 1} ({pat})'
            continue
        if fnmatch.fnmatchcase(text.lower(), pat.lower()):
            return int(r['pty']), f'rule {i + 1} ({pat})'
    if conf.get('numbers') and num is not None and num == int(num) and 0 <= num <= 31:
        return int(num), 'the value is a PTY number'
    d = conf.get('default', 'config')
    if d == 'keep':
        return None, 'no rule matched: left as it is'
    if d == 'config':
        return 'config', 'no rule matched: the PTY from the mux file'
    return int(d), 'no rule matched: default'


def fetch(url: str, timeout: float = 5.0):
    if not re.match(r'^https?://', url or '', re.I):
        raise DynPtyError('the URL must start with http:// or https://')
    req = urllib.request.Request(url, headers={'User-Agent': 'odr-mux-manager', 'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise DynPtyError(f'HTTP {e.code} from the API')
    except (urllib.error.URLError, OSError) as e:
        raise DynPtyError(f'cannot fetch: {getattr(e, "reason", e)}')
    if len(data) > MAX_BYTES:
        raise DynPtyError('the response is bigger than 256 kB')
    try:
        return json.loads(data.decode('utf-8-sig'))
    except ValueError as e:
        raise DynPtyError(f'not JSON: {e}')


def validate(conf: dict) -> dict:
    """Clean up a config posted by the UI."""
    out = {'enabled': bool(conf.get('enabled')), 'url': str(conf.get('url') or '').strip()[:2000],
           'path': str(conf.get('path') or '').strip()[:300], 'numbers': bool(conf.get('numbers')),
           'interval': max(MIN_INTERVAL, min(3600, parse_int(conf.get('interval'), 30) or 30)), 'rules': []}
    try:
        delay = float(conf.get('delay') or 0)
    except (TypeError, ValueError):
        raise DynPtyError('The delay must be a number of seconds.')
    if not 0 <= delay <= MAX_DELAY:
        raise DynPtyError(f'The delay must be 0..{MAX_DELAY} seconds.')
    out['delay'] = round(delay, 1)
    if out['enabled'] and not re.match(r'^https?://\S+$', out['url'], re.I):
        raise DynPtyError('Enter an http:// or https:// URL.')
    for r in (conf.get('rules') or [])[:100]:
        m = str(r.get('match', '')).strip()[:200]
        if not m:
            continue
        pty = parse_int(r.get('pty'))
        if pty is None or not 0 <= pty <= 31:
            raise DynPtyError(f'PTY for "{m}" must be 0..31.')
        out['rules'].append({'match': m, 'pty': pty})
    d = conf.get('default', 'config')
    if d in ('config', 'keep'):
        out['default'] = d
    else:
        d = parse_int(d)
        if d is None or not 0 <= d <= 31:
            raise DynPtyError('The default PTY must be 0..31, "config" or "keep".')
        out['default'] = d
    a = conf.get('announce') or {}
    cluster, match = str(a.get('cluster') or '').strip(), str(a.get('match') or '').strip()[:200]
    if cluster:
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', cluster):
            raise DynPtyError('The announcement cluster name may only use letters, digits, - and _.')
        if not match:
            raise DynPtyError('Enter the value that starts the announcement.')
        out['announce'] = {'cluster': cluster, 'match': match}
    return out


def announce_matches(value, match: str) -> bool:
    if value is None or isinstance(value, (dict, list)):
        return False
    return fnmatch.fnmatchcase(str(value).strip().lower(), match.strip().lower())


def evaluate(conf: dict, timeout: float = 5.0) -> dict:
    data = fetch(conf['url'], timeout)
    value = extract(data, conf.get('path', ''))
    pty, why = map_value(value, conf)
    return {'value': value if not isinstance(value, (dict, list)) else None, 'pty': pty, 'why': why}


class DynPty:
    """Background poller for all stations with dynamic PTY enabled."""

    def __init__(self, ws, cfg: dict):
        self.ws, self.cfg = ws, cfg
        self.path = Path(cfg['state_dir']) / 'dynpty.json'
        self.lock = threading.Lock()
        self.status: dict = {}
        self._due: dict = {}
        self._busy: set = set()
        self._ann: dict = {}   # station -> (cluster, matched last poll)
        self._pty_due: dict = {}   # station -> (pty, timer) for a delayed PTY change
        self._stop = threading.Event()
        self._thread = None

    # ------------------------------------------------------------------ storage
    def configs(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def get(self, key: str) -> Optional[dict]:
        return self.configs().get(key)

    def put(self, key: str, conf: Optional[dict]):
        with self.lock:
            all_ = self.configs()
            if conf is None:
                all_.pop(key, None)
            else:
                all_[key] = conf
            atomic_write(self.path, json.dumps(all_, indent=1), mode=0o640)
            self._due.pop(key, None)
            self._ann.pop(key, None)
            due = self._pty_due.pop(key, None)
            if due:
                due[1].cancel()
            if conf is None or not conf.get('enabled'):
                self.status.pop(key, None)

    def rename(self, old: str, new: str):
        if old == new:
            return
        conf = self.get(old)
        if conf is not None:
            self.put(new, conf)
            self.put(old, None)

    # ------------------------------------------------------------------ polling
    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name='dynpty', daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.wait(1.0):
            try:
                self.tick()
            except Exception:  # never let the loop die
                pass

    def tick(self, now: Optional[float] = None, wait: bool = False):
        now = now or time.time()
        threads = []
        for key, conf in self.configs().items():
            if not conf.get('enabled') or key in self._busy or self._due.get(key, 0) > now:
                continue
            self._due[key] = now + conf.get('interval', 30)
            self._busy.add(key)
            t = threading.Thread(target=self._poll_safe, args=(key, conf), daemon=True)
            t.start()
            threads.append(t)
        if wait:
            for t in threads:
                t.join()

    def _poll_safe(self, key, conf):
        try:
            self.status[key] = self.poll(key, conf)
        except Exception as e:
            prev = self.status.get(key) or {}
            self.status[key] = {**prev, 'ts': time.time(), 'error': str(e)}
        finally:
            self._busy.discard(key)

    def poll(self, key: str, conf: dict) -> dict:
        r = evaluate(conf)
        live = self.ws.live()
        st = live.station(key)
        if not st or not st.get('service_uid'):
            raise DynPtyError('this station is no longer in the mux')
        uid = st['service_uid']
        pty = r['pty']
        if pty == 'config':
            pty = parse_int(live.service(uid).get('pty'), 0)
        out = {'ts': time.time(), 'value': r['value'], 'why': r['why'], 'pty': pty, 'error': None,
               'name': PTY_NAMES[pty] if isinstance(pty, int) and 0 <= pty < 32 else None}
        ann = conf.get('announce')
        if pty is None and not ann:
            return out
        rc = RemoteControl.from_project(live, self.cfg)
        if rc is None:
            raise DynPtyError('the mux config has no remotecontrol section')
        delay = float(conf.get('delay') or 0)
        if pty is not None:
            cur = rc.get(uid, 'pty').strip()
            due = self._pty_due.get(key)
            if cur == str(pty):
                if due:                      # went back before the delayed change: drop it
                    due[1].cancel()
                    self._pty_due.pop(key, None)
            elif delay > 0:
                if not due or due[0] != pty:
                    if due:
                        due[1].cancel()
                    t = threading.Timer(delay, self._set_pty_later, (key, uid, pty))
                    t.daemon = True
                    self._pty_due[key] = (pty, t)
                    t.start()
                out['pending'] = pty
            else:
                rc.set_many([(uid, 'ptysd', 'dynamic'), (uid, 'pty', pty)])
                out['changed'] = True
            out['on_air'] = int(cur) if cur.isdigit() and 'pending' in out else pty
        if ann:
            out['announce'] = self._announce(key, ann, r['value'], rc, delay)
        return out

    def _set_pty_later(self, key: str, uid: str, pty: int):
        due = self._pty_due.get(key)
        if not due or due[0] != pty:
            return
        self._pty_due.pop(key, None)
        try:
            rc = RemoteControl.from_project(self.ws.live(), self.cfg)
            if rc is not None:
                rc.set_many([(uid, 'ptysd', 'dynamic'), (uid, 'pty', pty)])
                st = self.status.get(key)
                if st:
                    st.pop('pending', None)
                    st['on_air'] = pty
        except Exception as e:
            st = self.status.get(key)
            if st is not None:
                st['error'] = f'delayed PTY change: {e}'

    def _announce(self, key: str, ann: dict, value, rc, delay: float = 0) -> dict:
        """Start/stop the cluster on a change of match (edge-triggered), optionally delayed
        with odr-dabmux's own start_in / stop_in timers (same delay both ways keeps the order)."""
        name = ann['cluster']
        now = announce_matches(value, ann['match'])
        prev = self._ann.get(key)
        was = prev[1] if prev and prev[0] == name else None
        res = {'cluster': name, 'matched': now}
        try:
            ms = int(delay * 1000)
            if now and was is not True:
                rc.set(name, 'start_in', ms) if ms else rc.set(name, 'active', 1)
                res['action'] = 'started'
            elif not now and was is True:
                rc.set(name, 'stop_in', ms) if ms else rc.set(name, 'active', 0)
                res['action'] = 'stopped'
            if ms and res.get('action'):
                res['in'] = delay
        except Exception as e:
            res['error'] = str(e)
            return res          # try again next poll
        self._ann[key] = (name, now)
        return res
