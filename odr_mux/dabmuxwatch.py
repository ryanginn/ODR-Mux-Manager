"""Restart odr-dabmux once a build started from the web UI has finished.

The builder (odr-mux-manager-dabmux, run as root by the updater) installs a new odr-dabmux but
leaves the running multiplexer alone, so the new build is only used from its next start. When an
admin starts a build, rebuild or rollback with "restart when done", the web app leaves a marker;
this watcher waits for the builder to report that it is done and then restarts odr-dabmux the same
way the Restart button does. A failed build never restarts anything. Builds the updater starts on
its own (automatic patching after an update) don't leave a marker and don't restart.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Optional

STATUS = '/var/lib/odr-mux-manager-update/dabmux.json'
GIVE_UP = 3 * 3600          # a build that never reports back: forget the marker
NO_CHANGE = ('not activated', 'turned off', 'not installed')


class AutoRestart:
    def __init__(self, ws, cfg: dict, status_path: str = STATUS):
        self.ws, self.cfg = ws, cfg
        self.status_path = status_path
        self.state_dir = Path(cfg['state_dir'])
        self.marker = self.state_dir / 'dabmux-restart-after'
        self.result_path = self.state_dir / 'dabmux-restart-result.json'
        self._stop = threading.Event()
        self._thread = None

    # ------------------------------------------------------------------ marker
    def arm(self, action: str):
        tmp = self.marker.with_suffix('.tmp')
        tmp.write_text(json.dumps({'action': action, 'at': time.time()}))
        os.replace(tmp, self.marker)

    def disarm(self):
        try:
            self.marker.unlink()
        except FileNotFoundError:
            pass

    def armed(self) -> Optional[dict]:
        try:
            return json.loads(self.marker.read_text())
        except (FileNotFoundError, ValueError):
            return None

    def result(self) -> Optional[dict]:
        try:
            return json.loads(self.result_path.read_text())
        except (FileNotFoundError, ValueError):
            return None

    def _save_result(self, ok: bool, message: str):
        tmp = self.result_path.with_suffix('.tmp')
        tmp.write_text(json.dumps({'at': time.time(), 'ok': ok, 'message': message}))
        os.replace(tmp, self.result_path)

    # ------------------------------------------------------------------ loop
    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name='dabmux-restart', daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.wait(5.0):
            try:
                self.tick()
            except Exception:   # never let the loop die
                pass

    def tick(self, now: Optional[float] = None) -> Optional[str]:
        """One check. Returns what happened ('waiting', 'restarted', 'failed', 'skipped', …)."""
        m = self.armed()
        if not m:
            return None
        now = now or time.time()
        if now - m.get('at', 0) > GIVE_UP:
            self.disarm()
            return 'expired'
        if (self.state_dir / 'update-request').exists():
            return 'waiting'                      # the updater hasn't picked the request up yet
        try:
            st = json.loads(Path(self.status_path).read_text())
        except (OSError, ValueError):
            return 'waiting'
        if st.get('updated_at', 0) <= m.get('at', 0) or st.get('state') == 'running':
            return 'waiting'                      # not started yet, or still building
        self.disarm()
        msg = st.get('message') or ''
        if st.get('state') == 'error':
            self._save_result(False, f'The build failed, so odr-dabmux was not restarted: {msg}')
            return 'failed'
        if any(x in msg for x in NO_CHANGE):
            self._save_result(True, f'Nothing to restart: {msg}')
            return 'skipped'
        if not self.ws.configured:
            return 'skipped'
        try:
            log = self.ws.restart_dabmux()
        except Exception as e:
            self._save_result(False, f'The new odr-dabmux is installed but restarting it failed: {e}')
            return 'restart-failed'
        self._save_result(True, 'odr-dabmux was restarted with the new build. ' + ' '.join(log))
        return 'restarted'
