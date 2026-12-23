"""Scheduled changes: timed renames, PTY, source switches, stations on/off air and regional splits.

An event has a start time (once on a date, or weekly on some days) and an optional end time; a
weekly event can have several such slots (e.g. 18:00-20:00 on weekdays, plus 12:00-14:00 and a
longer 18:00-22:00 on Fridays), each with its own days, start and end. At
the start its actions are applied on their own - an unapplied draft is left alone - and, when an
end time is set, what they changed is written down and put back at the end. With a patched
odr-dabmux everything here goes on air without restarting the multiplexer; on a stock one, labels
and PTY still do, the rest restarts it.
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional

from . import ops
from .infofile import parse_int
from .textfix import check_label
from .config import atomic_write

ACTION_TYPES = ('label', 'pty', 'source', 'bitrate', 'offair', 'onair', 'own', 'share')
GRACE = 15 * 60          # an event without an end still starts this long after its time (manager restarted)
HISTORY = 200
_HHMM = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$')
_DATE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


class ScheduleError(ValueError):
    pass


# ---------------------------------------------------------------- validation
def _action(a: dict, i: int) -> dict:
    t = a.get('type')
    if t not in ACTION_TYPES:
        raise ScheduleError(f'Action {i}: choose what to do.')
    st = str(a.get('station') or '').strip()
    if not st:
        raise ScheduleError(f'Action {i}: choose a station.')
    out = {'type': t, 'station': st}
    if t == 'label':
        label = str(a.get('label') or '').strip()
        short = str(a.get('shortlabel') or '').strip() or None
        if not label:
            raise ScheduleError(f'Action {i}: enter the new label.')
        errs = [m for sev, m in check_label(label, short, f'Action {i}') if sev == 'error']
        if errs:
            raise ScheduleError(errs[0])
        out.update(label=label, shortlabel=short)
    elif t == 'pty':
        pty = parse_int(a.get('pty'))
        if pty is None or not 0 <= pty <= 31:
            raise ScheduleError(f'Action {i}: PTY must be 0..31.')
        out['pty'] = pty
    elif t == 'bitrate':
        br = parse_int(a.get('bitrate'))
        if br is None or not 8 <= br <= 384:
            raise ScheduleError(f'Action {i}: bitrate must be 8..384 kbps.')
        out['bitrate'] = br
    elif t == 'source':
        src = str(a.get('input') or '').strip()
        if not src:
            raise ScheduleError(f'Action {i}: enter the source (URL or device).')
        out['input'] = src[:2000]
    elif t == 'share':
        w = str(a.get('with') or '').strip()
        if not w or w == st:
            raise ScheduleError(f'Action {i}: choose the station whose audio it carries.')
        out['with'] = w
    return out


def _times(start: str, end: str, where: str):
    if not _HHMM.match(start):
        raise ScheduleError(f'{where}Start time must be HH:MM.')
    if end and not _HHMM.match(end):
        raise ScheduleError(f'{where}End time must be HH:MM (or empty).')
    if end == start:
        raise ScheduleError(f'{where}The end time is the same as the start time.')


def _slot(x, i: int, n: int) -> dict:
    if not isinstance(x, dict):
        raise ScheduleError(f'Time slot {i} is not valid.')
    where = f'Time slot {i}: ' if n > 1 else ''
    start = str(x.get('start') or '').strip()
    end = str(x.get('end') or '').strip()
    _times(start, end, where)
    days = sorted({d for d in (parse_int(v) for v in x.get('days') or []) if d is not None and 0 <= d <= 6})
    if not days:
        raise ScheduleError(f'{where}Choose at least one day.')
    return {'days': days, 'start': start, 'end': end}


def _mins(hhmm: str) -> int:
    h, m = map(int, hhmm.split(':'))
    return h * 60 + m


def _check_overlap(slots: List[dict]):
    """Two slots of one event may not run at the same time (one revert at a time)."""
    week = 7 * 1440
    spans = []
    for i, x in enumerate(slots):
        for d in x['days']:
            a = d * 1440 + _mins(x['start'])
            b = d * 1440 + (_mins(x['end']) if x['end'] else _mins(x['start']) + 1)
            if b <= a:
                b += 1440                     # ends after midnight
            spans.append((a, b, i))
    names = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
    for j, (a, b, i) in enumerate(spans):
        for (c, e, k) in spans[j + 1:]:
            for shift in (0, week, -week):
                if a < e + shift and c + shift < b:
                    raise ScheduleError(f'Time slots {min(i, k) + 1} and {max(i, k) + 1} overlap on '
                                        f'{names[(a // 1440) % 7]}: give each one its own time.')


def slots_of(ev: dict) -> List[dict]:
    if ev['repeat'] == 'once':
        return [{'start': ev['start'], 'end': ev.get('end') or ''}]
    return ev.get('slots') or [{'days': ev['days'], 'start': ev['start'], 'end': ev.get('end') or ''}]


def validate(ev: dict) -> dict:
    name = str(ev.get('name') or '').strip()[:80]
    if not name:
        raise ScheduleError('Give the event a name.')
    repeat = ev.get('repeat', 'once')
    if repeat not in ('once', 'weekly'):
        raise ScheduleError('Repeat must be once or weekly.')
    start = str(ev.get('start') or '').strip()
    end = str(ev.get('end') or '').strip()
    if repeat == 'once' or not ev.get('slots'):
        _times(start, end, '')
    out = {'name': name, 'enabled': bool(ev.get('enabled', True)), 'repeat': repeat, 'start': start, 'end': end}
    if repeat == 'once':
        date = str(ev.get('date') or '').strip()
        if not _DATE.match(date):
            raise ScheduleError('Choose a date.')
        try:
            datetime.strptime(date, '%Y-%m-%d')
        except ValueError:
            raise ScheduleError('Choose a valid date.')
        out['date'] = date
    else:
        slots = ev.get('slots')
        if not slots:
            slots = [{'days': ev.get('days'), 'start': start, 'end': end}]
        if not isinstance(slots, list) or len(slots) > 21:
            raise ScheduleError('At most 21 time slots per event.')
        out['slots'] = [_slot(x, i + 1, len(slots)) for i, x in enumerate(slots)]
        _check_overlap(out['slots'])
        # the first slot is also kept in the old fields (lists, older code)
        out.update(days=sorted({d for x in out['slots'] for d in x['days']}), start=out['slots'][0]['start'],
                   end=out['slots'][0]['end'])
    acts = ev.get('actions') or []
    if not acts:
        raise ScheduleError('Add at least one action.')
    if len(acts) > 20:
        raise ScheduleError('At most 20 actions per event.')
    out['actions'] = [_action(a, i + 1) for i, a in enumerate(acts)]
    seen = set()
    for a in out['actions']:
        k = ({'offair': 'air', 'onair': 'air', 'own': 'audio', 'share': 'audio'}.get(a['type'], a['type']), a['station'])
        if k in seen:
            raise ScheduleError(f'Two actions change the same thing on station {a["station"]}.')
        seen.add(k)
    return out


# ---------------------------------------------------------------- times
def _at(day: datetime, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(':'))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def _starts(ev: dict, now: datetime, days):
    """(start, slot) for every slot start on the days `days` from now."""
    if ev['repeat'] == 'once':
        x = slots_of(ev)[0]
        yield _at(datetime.strptime(ev['date'], '%Y-%m-%d'), x['start']), x
        return
    for off in days:
        day = now + timedelta(days=off)
        for x in slots_of(ev):
            if day.weekday() in x['days']:
                yield _at(day, x['start']), x


def occurrence(ev: dict, now: datetime) -> Optional[datetime]:
    """The latest start at or before now."""
    past = [s for s, _ in _starts(ev, now, range(-7, 1)) if s <= now]
    return max(past) if past else None


def next_start(ev: dict, now: datetime) -> Optional[datetime]:
    nxt = [s for s, _ in _starts(ev, now, range(0, 8)) if s > now]
    return min(nxt) if nxt else None


def _slot_at(ev: dict, start: datetime) -> dict:
    """The slot a start belongs to; for a start by hand ("Run now"), the slot whose start was last."""
    for s, x in _starts(ev, start, (0,)):
        if s == start.replace(second=0, microsecond=0):
            return x
    last = [(s, x) for s, x in _starts(ev, start, range(-7, 1)) if s <= start]
    return max(last, key=lambda t: t[0])[1] if last else slots_of(ev)[0]


def end_of(ev: dict, start: datetime) -> Optional[datetime]:
    end = _slot_at(ev, start).get('end')
    if not end:
        return None
    e = _at(start, end)
    return e if e > start else e + timedelta(days=1)


# ---------------------------------------------------------------- applying
def _station(p, key):
    st = p.station(key)
    if not st:
        raise ops.OpError(f'station {key} is not on air')
    return st


def snapshot(p, actions: List[dict]) -> List[dict]:
    """Actions that put back what the given actions change, in the order to run them."""
    offair = {o['id'] for o in ops.offair_stations(p)}
    shared = {o['id']: o['with'] for o in ops.shared_stations(p)}
    rev = []
    for a in actions:
        t, key = a['type'], a['station']
        if t == 'own':
            if key in shared:
                rev.append({'type': 'share', 'station': key, 'with': shared[key]})
            continue
        if t == 'share':
            if key not in shared and p.station(key):
                rev.append({'type': 'own', 'station': key})
            continue
        if t == 'offair':
            if key not in offair:
                rev.append({'type': 'onair', 'station': key})
            continue
        if t == 'onair':
            if key in offair:
                rev.append({'type': 'offair', 'station': key})
            continue
        st = p.station(key)
        if not st and key in shared:
            # its service is on air: read it as it would be with its own audio
            import copy
            q = copy.deepcopy(p)
            ops.put_on_air(q, key, check=False)
            st = q.station(key)
        if not st:
            continue   # off air: nothing to put back
        if t == 'label':
            rev.append({'type': 'label', 'station': key, 'label': st['label'], 'shortlabel': st.get('shortlabel')})
        elif t == 'pty':
            rev.append({'type': 'pty', 'station': key, 'pty': parse_int((st['service'] or {}).get('pty'), 0)})
        elif t == 'bitrate':
            rev.append({'type': 'bitrate', 'station': key, 'bitrate': st['bitrate']})
        elif t == 'source' and st.get('encoder'):
            rev.append({'type': 'source', 'station': key, 'input': st['encoder'].get('input')})
    return list(reversed(rev))


def run_actions(p, actions: List[dict]):
    """Make the changes on a project (the live files or a draft)."""
    fs = []
    for a in actions:
        t, key = a['type'], a['station']
        if t == 'offair':
            if not any(o['id'] == key for o in ops.offair_stations(p)):
                ops.take_off_air(p, key, time.strftime('%Y-%m-%d %H:%M') + ' (schedule)')
            continue
        if t == 'onair':
            if any(o['id'] == key for o in ops.offair_stations(p)):
                ops.put_on_air(p, key)
            continue
        if t == 'own':
            if any(o['id'] == key for o in ops.shared_stations(p)):
                ops.put_on_air(p, key)
            continue
        if t == 'share':
            if not any(o['id'] == key for o in ops.shared_stations(p)):
                ops.share_audio(p, key, a['with'], time.strftime('%Y-%m-%d %H:%M') + ' (schedule)')
            continue
        if not p.station(key) and any(o['id'] == key for o in ops.shared_stations(p)):
            fs += ops.edit_off_air(p, key, lambda q, a=a: _run_one(q, a)) or []
        else:
            fs += _run_one(p, a)
    return fs


def _run_one(p, a: dict) -> list:
    t, key = a['type'], a['station']
    fs = []
    st = _station(p, key)
    if t == 'label':
        svc = {'label': a['label']}
        if a.get('shortlabel'):
            svc['shortlabel'] = a['shortlabel']
        elif st.get('shortlabel'):
            svc['shortlabel'] = None
        fs += ops.update_station(p, key, {'service': svc}) or []
    elif t == 'pty':
        fs += ops.update_station(p, key, {'service': {'pty': str(a['pty'])}}) or []
    elif t == 'bitrate':
        fs += ops.update_station(p, key, {'subchannel': {'bitrate': str(a['bitrate'])}}) or []
    elif t == 'source':
        fs += ops.update_station(p, key, {'encoder': {'input': a['input']}}) or []
    return fs


def describe(a: dict) -> str:
    t, k = a['type'], a['station']
    return {'label': lambda: f'{k}: label "{a.get("label")}"' + (f' / "{a["shortlabel"]}"' if a.get('shortlabel') else ''),
            'pty': lambda: f'{k}: PTY {a.get("pty")}',
            'bitrate': lambda: f'{k}: {a.get("bitrate")} kbps',
            'source': lambda: f'{k}: source switched',
            'offair': lambda: f'{k}: off air',
            'onair': lambda: f'{k}: on air',
            'own': lambda: f'{k}: own audio (opt-out)',
            'share': lambda: f'{k}: carries {a.get("with")}\'s audio'}[t]()


def _fmt(ts) -> Optional[str]:
    return datetime.fromtimestamp(ts).strftime('%a %d %b %H:%M') if ts else None


class Scheduler:
    def __init__(self, ws, cfg: dict, precheck=None):
        self.ws, self.cfg = ws, cfg
        self.precheck = precheck
        self.path = Path(cfg['state_dir']) / 'schedule.json'
        self.lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None

    # ------------------------------------------------------------ storage
    def load(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            d = {}
        d.setdefault('events', [])
        d.setdefault('state', {})
        d.setdefault('history', [])
        return d

    def save(self, d: dict):
        d['history'] = d['history'][-HISTORY:]
        atomic_write(self.path, json.dumps(d, indent=1), mode=0o640)

    def event(self, eid: str) -> Optional[dict]:
        return next((e for e in self.load()['events'] if e['id'] == eid), None)

    def create(self, data: dict, user: str = '', now: Optional[datetime] = None) -> dict:
        ev = validate(data)
        ev['id'] = uuid.uuid4().hex[:10]
        ev['created'] = time.time()
        ev['created_by'] = user
        with self.lock:
            d = self.load()
            d['events'].append(ev)
            d['state'][ev['id']] = self._skip_past(ev, {}, now)
            self.save(d)
        return ev

    @staticmethod
    def _skip_past(ev: dict, st: dict, now: Optional[datetime] = None) -> dict:
        # starts that were over before the event was made (or re-timed) are not 'missed'; one whose
        # end window is still open runs straight away
        now = now or datetime.now()
        occ = occurrence(ev, now)
        if occ is not None:
            end = end_of(ev, occ)
            if end is None or end <= now:
                st['last_occ'] = max(st.get('last_occ', 0), occ.timestamp())
        return st

    def update(self, eid: str, data: dict) -> dict:
        ev = validate(data)
        with self.lock:
            d = self.load()
            for i, e in enumerate(d['events']):
                if e['id'] == eid:
                    ev = {**e, **ev}
                    d['events'][i] = ev
                    st = d['state'].get(eid) or {}
                    # a changed start time may run again today; one already started keeps its end
                    if (e.get('start'), e.get('end'), e.get('date'), e.get('days'), e.get('slots')) != \
                            (ev['start'], ev.get('end'), ev.get('date'), ev.get('days'), ev.get('slots')):
                        st.pop('last_occ', None)
                        st = self._skip_past(ev, st)
                    d['state'][eid] = st
                    self.save(d)
                    return ev
        raise ScheduleError('No such event.')

    def delete(self, eid: str, user: str = '') -> dict:
        with self.lock:
            res = {'ok': True}
            st = self.load()['state'].get(eid) or {}
            if st.get('active'):
                res = self.end_now(eid, user)
                if not res.get('written', res.get('ok')):
                    return res
            d = self.load()
            d['events'] = [e for e in d['events'] if e['id'] != eid]
            d['state'].pop(eid, None)
            self.save(d)
            return {**res, 'ok': True}

    # ------------------------------------------------------------ running
    def _apply(self, actions, summary, user='scheduler') -> dict:
        res = self.ws.apply_change(lambda p: run_actions(p, actions), user=user, summary=summary,
                                   precheck=self.precheck)
        # the files were written even when a reload failed afterwards: the change is made, and an
        # event with an end has to be put back at its end all the same
        res['written'] = bool(res.get('ok') or res.get('backup'))
        return res

    def _log(self, d, ev, phase, res, now):
        d['history'].append({'ts': now, 'event': ev['id'], 'name': ev['name'], 'phase': phase,
                             'ok': bool(res.get('ok')), 'live': bool(res.get('live')),
                             'message': res.get('message', '')})

    def start_now(self, eid: str, user: str = 'scheduler', now: Optional[datetime] = None, occ=None) -> dict:
        now = now or datetime.now()
        with self.lock:
            d = self.load()
            ev = next((e for e in d['events'] if e['id'] == eid), None)
            if ev is None:
                raise ScheduleError('No such event.')
            st = d['state'].get(eid) or {}
            if st.get('active'):
                return {'ok': False, 'message': 'This event is already running.'}
            has_end = end_of(ev, occ or now) is not None
            try:
                revert = snapshot(self.ws.live(), ev['actions']) if has_end else []
            except Exception:
                revert = []
            res = self._apply(ev['actions'], f'schedule: {ev["name"]}', user)
            d = self.load()   # apply took a while; reload before writing
            st = d['state'].get(eid) or {}
            if res['written']:
                occ = occ or now
                end = end_of(ev, occ) if has_end else None
                if end and end <= now:
                    end = end_of(ev, now)
                st.update(last_occ=occ.timestamp(), last_start=time.time(), attempts=0)
                if end:
                    st.update(active=True, end_at=end.timestamp(), revert=revert, end_attempts=0)
            st['last'] = {'ts': time.time(), 'phase': 'start', 'ok': bool(res.get('ok')), 'message': res.get('message', '')}
            d['state'][eid] = st
            self._log(d, ev, 'start', res, time.time())
            self.save(d)
            return res

    def end_now(self, eid: str, user: str = 'scheduler', now: Optional[datetime] = None) -> dict:
        now_ts = (now or datetime.now()).timestamp()
        with self.lock:
            d = self.load()
            ev = next((e for e in d['events'] if e['id'] == eid), None)
            st = d['state'].get(eid) or {}
            if ev is None or not st.get('active'):
                return {'ok': False, 'message': 'This event is not running.'}
            res = self._apply(st.get('revert') or [], f'schedule: {ev["name"]} ends', user)
            d = self.load()
            st = d['state'].get(eid) or {}
            if res['written']:
                st.update(active=False, end_at=None, revert=[], end_attempts=0, last_end=time.time(),
                          last_occ=max(st.get('last_occ', 0), now_ts))
            else:
                st['end_attempts'] = st.get('end_attempts', 0) + 1
                st['retry_at'] = time.time() + 60
            st['last'] = {'ts': time.time(), 'phase': 'end', 'ok': bool(res.get('ok')), 'message': res.get('message', '')}
            d['state'][eid] = st
            self._log(d, ev, 'end', res, time.time())
            self.save(d)
            return res

    def tick(self, now: Optional[datetime] = None):
        if not self.ws.configured:
            return
        now = now or datetime.now()
        ts = now.timestamp()
        d = self.load()
        for ev in d['events']:
            st = d['state'].get(ev['id']) or {}
            if st.get('active'):
                if st.get('end_at') and ts >= st['end_at'] and ts >= st.get('retry_at', 0):
                    self.end_now(ev['id'], now=now)
                continue
            if not ev.get('enabled', True) or ts < st.get('retry_at', 0):
                continue
            occ = occurrence(ev, now)
            if occ is None or occ.timestamp() <= st.get('last_occ', 0):
                continue
            end = end_of(ev, occ)
            late = (end is not None and now >= end) or (end is None and ts - occ.timestamp() > GRACE)
            if late:
                self._mark(ev['id'], occ, 'missed', 'the manager was not running at its start time')
                continue
            res = self.start_now(ev['id'], occ=occ, now=now)
            if not res.get('written', res.get('ok')):
                busy = 'running' in (res.get('message') or '')
                with self.lock:
                    d2 = self.load()
                    st2 = d2['state'].get(ev['id']) or {}
                    st2['attempts'] = st2.get('attempts', 0) + 1
                    if st2['attempts'] >= (30 if busy else 3):
                        st2['last_occ'] = occ.timestamp()
                        st2['attempts'] = 0
                    else:
                        st2['retry_at'] = time.time() + 60
                    d2['state'][ev['id']] = st2
                    self.save(d2)

    def _mark(self, eid, occ, phase, message):
        with self.lock:
            d = self.load()
            ev = next((e for e in d['events'] if e['id'] == eid), None)
            st = d['state'].get(eid) or {}
            st['last_occ'] = occ.timestamp()
            st['last'] = {'ts': time.time(), 'phase': phase, 'ok': False, 'message': message}
            d['state'][eid] = st
            if ev:
                self._log(d, ev, phase, {'ok': False, 'message': message}, time.time())
            self.save(d)

    def overview(self, now: Optional[datetime] = None) -> dict:
        now = now or datetime.now()
        d = self.load()
        out = []
        for ev in d['events']:
            st = d['state'].get(ev['id']) or {}
            nxt = next_start(ev, now) if ev.get('enabled', True) else None
            out.append({**ev, 'active': bool(st.get('active')), 'end_at': st.get('end_at'),
                        'end_text': _fmt(st.get('end_at')) if st.get('active') else None,
                        'next': nxt.timestamp() if nxt else None, 'next_text': _fmt(nxt.timestamp()) if nxt else None,
                        'last': {**st['last'], 'text': _fmt(st['last']['ts'])} if st.get('last') else None,
                        'summary': [describe(a) for a in ev['actions']]})
        out.sort(key=lambda e: (not e['active'], e['next'] or 1e12, e['name'].lower()))
        hist = [{**x, 'text': _fmt(x['ts'])} for x in reversed(d['history'][-50:])]
        return {'events': out, 'history': hist, 'now': now.timestamp(), 'now_text': now.strftime('%a %d %b %Y %H:%M'),
                'tz': time.strftime('%Z')}

    # ------------------------------------------------------------ thread
    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name='scheduler', daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.wait(5.0):
            try:
                self.tick()
            except Exception:  # never let the loop die
                pass


def make_precheck(ws, cfg: dict):
    """The checks Apply runs: config errors, then odr-dabmux test-parsing the new mux file."""
    def precheck(p) -> Optional[str]:
        from . import checker, capabilities
        from .validate import check_with_dabmux
        errors = [i for i in checker.check(p, manager_port=cfg.get('port')) if i['severity'] == 'error']
        if errors:
            return 'refused, the result would have errors: ' + '; '.join(e['message'] for e in errors[:3])
        if cfg.get('validate_with_dabmux', True) and ws.live().texts()['mux'] != p.texts()['mux']:
            dm = (capabilities.detect(cfg).get('tools') or {}).get('odr-dabmux')
            v = check_with_dabmux(p.texts()['mux'], dm)
            if not v['ok']:
                return f'refused, odr-dabmux rejects the result: {v["message"]}'
        return None
    return precheck
