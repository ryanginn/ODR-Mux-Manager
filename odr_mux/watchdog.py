"""Keep encoders and helper programs running.

supervisord's own ``autorestart`` only covers a program that crashes after it started: one that
fails quickly a few times in a row (a stream that is down, a missing file) goes FATAL and
supervisord gives up on it for good. And an odr-audioenc that still runs but no longer delivers
anything (a stalled stream) looks fine to supervisord.

The watchdog runs with the monitor. For every station's encoders, and for the helper programs
attached to a station or watched on the Processes page (a DL Plus script, a now-playing fetcher…),
it:

* starts again a program that is FATAL or EXITED (one that was stopped on purpose, STOPPED, is
  left alone), waiting longer after each attempt that did not hold (10 s, 30 s, 1, 2, 5 min…);
* restarts a station's audio encoder when odr-dabmux has received no data from it for a while
  (``nodata_secs``; 0 turns this off).

Helper programs are kept in state_dir/watchdog.json: program name -> {station, watch}. They can be
in the mux's supervisor files (then the manager can also edit and remove them) or anywhere else
supervisord reads.
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

DOWN = ('FATAL', 'EXITED')
DELAYS = (10, 30, 60, 120, 300)        # after the 1st, 2nd... attempt; then every 5 min
HELD = 300                             # running this long counts as fixed: the delays start over
LOG_MAX = 200


class Watchdog:
    def __init__(self, ws, cfg: dict):
        self.ws, self.cfg = ws, cfg
        self.path = Path(cfg['state_dir']) / 'watchdog.json' if cfg.get('state_dir') else None
        self.lock = threading.Lock()
        self._tries: Dict[str, dict] = {}        # name -> {n, next, last}
        self._nodata_since: Dict[str, float] = {}
        # starts go through one worker thread: supervisor waits for each program to come up (or
        # fail), and the monitor must not wait for that
        self._jobs: 'queue.Queue' = queue.Queue()
        self._worker = None
        self.sync = False                        # tests: run starts at once

    # ------------------------------------------------------------------ state
    def load(self) -> dict:
        d = {}
        if self.path and self.path.exists():
            try:
                d = json.loads(self.path.read_text())
            except (OSError, ValueError):
                d = {}
        d.setdefault('enabled', True)
        d.setdefault('nodata_secs', 60)
        d.setdefault('helpers', {})
        d.setdefault('log', [])
        return d

    def _save(self, d: dict):
        if not self.path:
            return
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(d, indent=1))
        os.replace(tmp, self.path)

    def settings(self, enabled=None, nodata_secs=None) -> dict:
        with self.lock:
            d = self.load()
            if enabled is not None:
                d['enabled'] = bool(enabled)
            if nodata_secs is not None:
                n = int(nodata_secs)
                if n and not 15 <= n <= 3600:
                    raise ValueError('No-data restart: 15 to 3600 seconds, or 0 for off.')
                d['nodata_secs'] = n
            self._save(d)
            return {'enabled': d['enabled'], 'nodata_secs': d['nodata_secs']}

    def helpers(self) -> Dict[str, dict]:
        return self.load()['helpers']

    def set_helper(self, name: str, station: Optional[str], watch: bool):
        with self.lock:
            d = self.load()
            if station or watch:
                d['helpers'][name] = {'station': station or None, 'watch': bool(watch)}
            else:
                d['helpers'].pop(name, None)
            self._save(d)

    def forget(self, names: List[str]):
        with self.lock:
            d = self.load()
            for n in names:
                d['helpers'].pop(n, None)
            self._save(d)

    def rename_station(self, old: str, new: str):
        """A station's SId changed: its helpers follow."""
        if old == new:
            return
        with self.lock:
            d = self.load()
            for h in d['helpers'].values():
                if h.get('station') == old:
                    h['station'] = new
            self._save(d)

    def helpers_of(self, station: str) -> List[str]:
        return sorted(n for n, h in self.helpers().items() if h.get('station') == station)

    def log(self) -> List[dict]:
        return self.load()['log']

    def _note(self, name: str, why: str, ok: bool, message: str = ''):
        with self.lock:
            d = self.load()
            d['log'].insert(0, {'ts': time.time(), 'text': time.strftime('%Y-%m-%d %H:%M:%S'), 'name': name,
                                'why': why, 'ok': ok, 'message': message[:300]})
            del d['log'][LOG_MAX:]
            self._save(d)

    # ------------------------------------------------------------------ watching
    def watched(self, stations: List[dict]) -> Dict[str, dict]:
        """name -> {station, kind} of every program the watchdog looks after."""
        out = {}
        for s in stations:
            for kind in ('audio_program', 'pad_program', 'dmb_program'):
                if s.get(kind):
                    out[s[kind]] = {'station': s['id'], 'kind': kind.split('_')[0]}
        for name, h in self.helpers().items():
            if h.get('watch') and name not in out:
                out[name] = {'station': h.get('station'), 'kind': 'helper'}
        return out

    def _due(self, name: str, now: float) -> bool:
        t = self._tries.get(name)
        return t is None or now >= t['next']

    def _restart(self, name: str, why: str, now: float, start_only: bool):
        t = self._tries.get(name) or {'n': 0}
        t['n'] += 1
        t['last'] = now
        t['next'] = now + DELAYS[min(t['n'] - 1, len(DELAYS) - 1)]
        self._tries[name] = t
        job = (name, why, start_only, t['n'])
        if self.sync:
            self._run_job(job)
            return
        self._jobs.put(job)
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._work, name='watchdog', daemon=True)
            self._worker.start()

    def _work(self):
        while True:
            try:
                job = self._jobs.get(timeout=60)
            except queue.Empty:
                return
            self._run_job(job)

    def _run_job(self, job):
        name, why, start_only, n = job
        sup = self.ws.supervisor()
        try:
            if start_only:
                sup.start(name)
            else:
                sup.restart(name)
            self._note(name, why, True, f'started again (attempt {n})')
        except Exception as e:
            msg = str(e)
            if 'SPAWN_ERROR' in msg or 'spawn error' in msg:
                msg = f'attempt {n}: it failed again straight away (see its log)'
            elif 'ALREADY_STARTED' in msg or 'already started' in msg:
                self._note(name, why, True, 'it was already running again')
                return
            self._note(name, why, False, msg)

    def tick(self, stations: List[dict], procs: Optional[dict], snap_stations: dict, now: Optional[float] = None):
        """Called by the monitor with fresh supervisor states (procs) and its per-station snapshot."""
        now = now or time.time()
        d = self.load()
        if not d['enabled'] or procs is None:
            return
        if (getattr(self.ws, 'progress', None) or {}).get('running'):
            return                                  # an Apply stops and starts things itself
        watched = self.watched(stations)
        for name, w in watched.items():
            pi = procs.get(name)
            if not pi:
                continue                            # not loaded (yet): nothing to start
            state = pi.get('statename')
            t = self._tries.get(name)
            if state == 'RUNNING':
                start = pi.get('start') or 0
                if t and start and now - start >= HELD:
                    self._tries.pop(name, None)     # it held: start counting again next time
                continue
            if state in DOWN and self._due(name, now):
                self._restart(name, f'{state.lower()}', now, start_only=True)
        # an audio encoder that runs but odr-dabmux gets nothing from
        secs = int(d.get('nodata_secs') or 0)
        for s in stations:
            name = s.get('audio_program')
            if not name or not secs:
                continue
            snap = snap_stations.get(s['id']) or {}
            pi = procs.get(name) or {}
            nodata = str(snap.get('input_state') or '').startswith('NoData')
            if not nodata or pi.get('statename') != 'RUNNING':
                self._nodata_since.pop(name, None)
                continue
            since = self._nodata_since.setdefault(name, now)
            up = now - (pi.get('start') or now)
            if now - since >= secs and up >= secs and self._due(name, now):
                self._restart(name, f'no data for {int(now - since)} s', now, start_only=False)
                self._nodata_since.pop(name, None)

    def status(self, procs: Optional[dict]) -> Dict[str, dict]:
        """name -> {attempts, next} for programs it is retrying."""
        now = time.time()
        return {n: {'attempts': t['n'], 'next_in': max(0, int(t['next'] - now))} for n, t in self._tries.items()}
