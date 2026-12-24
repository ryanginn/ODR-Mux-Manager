"""Draft handling, diffs, Apply (with backups) and rollback.

The *live* project is what is on disk. Edits go to a *draft* (serialised file texts plus pending
filesystem operations) kept in the state dir, so several editors share one set of pending
changes and a restart doesn't lose them. Apply writes the draft to disk.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import List, Optional

from .config import atomic_write
from . import livectl
from .project import Project
from .secrets import mask_text
from .supervisor_rpc import Supervisor


def _hash_texts(texts: dict) -> str:
    h = hashlib.sha256()
    h.update(texts['mux'].encode('utf-8', 'surrogateescape'))
    for k in sorted(texts['sups']):
        h.update(k.encode())
        h.update(texts['sups'][k].encode('utf-8', 'surrogateescape'))
    return h.hexdigest()


class Workspace:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.RLock()
        # live progress of a running Apply/rollback, polled by the UI
        self.progress = {'running': False, 'step': '', 'started': None, 'steps': []}
        self.state_dir = Path(cfg['state_dir'])
        self.draft_path = self.state_dir / 'draft.json'
        self.backup_dir = self.state_dir / 'backups'
        self._draft = None
        self._load_draft()

    # ---------------------------------------------------------------- config
    @property
    def configured(self) -> bool:
        return bool(self.cfg.get('project_root') and self.cfg.get('mux_path'))

    def settings(self) -> dict:
        return {'encoder_user': self.cfg.get('encoder_user'), 'stats_dir': self.cfg.get('stats_dir', '/var/tmp'),
                'tone_dir': self.cfg.get('tone_dir')}

    def live(self) -> Project:
        if not self.configured:
            raise RuntimeError('no mux folder has been imported yet')
        return Project.load(self.cfg['project_root'], self.cfg['mux_path'], self.cfg.get('supervisor_paths') or [],
                            settings=self.settings())

    def supervisor(self) -> Supervisor:
        return Supervisor(self.cfg.get('supervisor_socket', '/var/run/supervisor.sock'),
                          self.cfg.get('supervisorctl', 'supervisorctl'), self.cfg.get('supervisor_conf'),
                          use_sudo=self.cfg.get('supervisor_sudo') or 'auto',
                          restart_cmd=self.cfg.get('supervisor_restart_cmd') or 'sudo -n systemctl restart supervisor')

    # ---------------------------------------------------------------- draft
    def _load_draft(self):
        try:
            self._draft = json.loads(self.draft_path.read_text())
        except (FileNotFoundError, ValueError):
            self._draft = None

    def _save_draft(self):
        if self._draft is None:
            self.draft_path.unlink(missing_ok=True)
        else:
            atomic_write(self.draft_path, json.dumps(self._draft), mode=0o600)

    def has_draft(self) -> bool:
        return self._draft is not None

    def draft(self) -> Project:
        """The project as it will be after Apply (live + pending edits)."""
        with self.lock:
            if self._draft is None:
                return self.live()
            return Project.from_texts(self.cfg['project_root'], self.cfg['mux_path'], self._draft['texts'],
                                      settings=self.settings())

    def edit(self, fn, user: str = '', summary: str = ''):
        """Run fn(project) on the draft and store the result. fn returns fs ops (list) or a dict with 'fs'."""
        with self.lock:
            live = self.live() if self._draft is None else None
            base_texts = live.texts() if live else None
            p = live or self.draft()
            res = fn(p)
            fs = res if isinstance(res, list) else (res or {}).get('fs', []) if isinstance(res, dict) else []
            texts = p.texts()
            if self._draft is None:
                self._draft = {'base': _hash_texts(base_texts), 'texts': texts, 'fs': [], 'log': [],
                               'started': time.time()}
            self._draft['texts'] = texts
            self._draft['fs'] = self._draft.get('fs', []) + list(fs or [])
            self._draft['log'].append({'ts': time.time(), 'user': user, 'summary': summary})
            # drop the draft when it ended up identical to the live files and has no fs ops
            if not self._draft['fs'] and self._is_noop(texts):
                self._draft = None
            self._save_draft()
            return res

    def replace_draft(self, texts: dict, user: str = '', summary: str = ''):
        """Make `texts` the draft (a restored backup): reviewed and applied like any other change."""
        with self.lock:
            live = self.live()
            Project.from_texts(self.cfg['project_root'], self.cfg['mux_path'], texts, settings=self.settings()).stations()
            if self._draft is None:
                self._draft = {'base': _hash_texts(live.texts()), 'fs': [], 'log': [], 'started': time.time()}
            self._draft['texts'] = texts
            self._draft['log'].append({'ts': time.time(), 'user': user, 'summary': summary})
            if not self._draft['fs'] and self._is_noop(texts):
                self._draft = None
            self._save_draft()
            return self._draft is not None

    def _is_noop(self, texts) -> bool:
        try:
            live = self.live().texts()
        except Exception:
            return False
        return live['mux'] == texts['mux'] and live['sups'] == texts['sups'] and not texts.get('parked')

    def discard(self):
        with self.lock:
            self._draft = None
            self._save_draft()

    def draft_info(self) -> dict:
        if self._draft is None:
            return {'pending': False}
        stale = False
        try:
            stale = _hash_texts(self.live().texts()) != self._draft['base']
        except Exception:
            pass
        return {'pending': True, 'since': self._draft.get('started'), 'log': self._draft.get('log', [])[-50:],
                'fs': self._draft.get('fs', []), 'stale': stale}

    def diff(self, mask=True) -> List[dict]:
        live = self.live().texts()
        d = self.draft().texts()
        out = []
        files = [(str(self.cfg['mux_path']), live['mux'], d['mux'])]
        for path in sorted(set(live['sups']) | set(d['sups'])):
            files.append((path, live['sups'].get(path, ''), d['sups'].get(path, '')))
        for path, a, b in files:
            if a == b:
                continue
            udiff = ''.join(difflib.unified_diff(a.splitlines(True), b.splitlines(True), path, path, n=3))
            if mask:
                udiff = mask_text(udiff)
            out.append({'path': path, 'diff': udiff, 'new': not a})
        return out

    # ---------------------------------------------------------------- live changes
    def live_plan(self, live: Optional[Project] = None, draft: Optional[Project] = None) -> dict:
        """How Apply will put the draft on air: a live change over the remote control, or a restart."""
        live = live or self.live()
        draft = draft or self.draft()
        lt, dt = live.texts(), draft.texts()
        if lt['mux'] == dt['mux']:
            return {'mux_changed': False, 'live': False, 'commands': [], 'changes': [], 'why': ''}
        fs = [op for op in (self._draft or {}).get('fs', [])]
        plan = livectl.live_plan(live, draft, sups_changed=lt['sups'] != dt['sups'], fs_ops=bool(fs))
        plan['mux_changed'] = True
        if plan['live'] and not self.cfg.get('live_apply', True):
            plan.update(live=False, why='live changes are turned off in Settings')
        rc = livectl.RemoteControl.from_project(live, self.cfg)
        if plan['live'] and rc is None:
            plan.update(live=False, why='the mux config has no remotecontrol section (telnetport / zmqendpoint)')
        plan['mode'] = 'rc' if plan['live'] else 'restart'
        if not plan['live'] and rc is not None and self.cfg.get('live_apply', True):
            ok, why = livectl.reconfigure_check(live, draft)
            if ok:
                try:
                    has = rc.features().get('reconfigure')
                except Exception:
                    has = False
                if has:
                    plan.update(live=True, mode='reconfigure', commands=[('mux', 'reconfigure', 1)],
                                changes=['the running odr-dabmux loads the new config (no restart)'], why='')
                    on_air = self.on_air_layout(live)
                    try:
                        new = draft.cu_layout({k: v[0] for k, v in on_air.items()}) if on_air else {}
                    except ValueError as e:
                        plan.update(live=False, mode='restart',
                                    why=f'{e}: odr-dabmux restarts to pack the subchannels again')
                    else:
                        moved = [k for k, (st, _) in new.items() if on_air and k in on_air and on_air[k][0] != st]
                        plan['moves'] = [f'{k}: CU {on_air[k][0]} → {new[k][0]}' for k in moved]
                        plan['changes'].append('subchannels that stay keep their CU position' if not moved
                                               else 'moves ' + ', '.join(plan['moves']))
                else:
                    plan['why'] += '; the running odr-dabmux has no live reconfiguration (Settings → odr-dabmux)'
            else:
                plan['why'] += f'; {why}' if plan['why'] else why
        return plan

    def on_air_layout(self, live: Optional[Project] = None, max_age: float = 3.0) -> Optional[dict]:
        """{subchannel uid: (start, size)} from the running (patched) odr-dabmux, or None."""
        now = time.time()
        cached = getattr(self, '_layout_cache', None)
        # an odr-dabmux that does not answer is asked again only every 15 s (each try waits ~1 s)
        if cached and now - cached[0] < (max_age if cached[1] is not None else max(max_age, 15.0)):
            return cached[1]
        res = None
        try:
            rc = livectl.RemoteControl.from_project(live or self.live(), self.cfg)
            if rc is not None:
                rc.timeout = 1.0
                res = rc.layout() or None
        except Exception:
            res = None
        self._layout_cache = (now, res)
        return res

    def cu_positions(self) -> dict:
        """CU positions for the bars: what is on air (or how odr-dabmux would pack the live files)
        and where the draft's subchannels will go."""
        live = self.live()
        on_air = self.on_air_layout(live)
        try:
            live_pos = on_air or live.cu_layout()
        except ValueError:
            live_pos = {}
        out = {'live': {k: v[0] for k, v in live_pos.items()}, 'measured': bool(on_air)}
        if self.has_draft():
            try:
                out['draft'] = {k: v[0] for k, v in self.draft().cu_layout(out['live'] if on_air else None).items()}
            except ValueError as e:
                out['draft'], out['draft_error'] = {}, str(e)
        return out

    def send_live(self, project: Project, commands) -> List[str]:
        rc = livectl.RemoteControl.from_project(project, self.cfg)
        if rc is None:
            raise livectl.RCError('no remote control configured')
        rc.set_many(commands)
        return [f'live: set {m} {p} {v}' for m, p, v in commands]

    # ---------------------------------------------------------------- apply
    def step(self, text: str):
        now = time.time()
        if self.progress['steps']:
            self.progress['steps'][-1]['secs'] = round(now - self.progress['steps'][-1]['ts'], 1)
        self.progress['steps'].append({'text': text, 'ts': now})
        self.progress['step'] = text

    def begin(self, what: str):
        self.progress = {'running': True, 'what': what, 'step': '', 'started': time.time(), 'steps': []}

    def end(self):
        self.step('Done')
        self.progress['running'] = False
        self.progress['finished'] = time.time()

    def apply(self, user: str = '', dry_run: bool = False, how: str = 'auto') -> dict:
        """how: auto (live when it can, else as in Settings) | update (reread/update, restart odr-dabmux
        when the mux changed) | restart (restart the supervisor service) | none (write the files only)."""
        if how not in ('auto', 'update', 'restart', 'none'):
            how = 'auto'
        with self.lock:
            if self._draft is None:
                return {'ok': True, 'message': 'Nothing to apply.', 'log': []}
            live = self.live()
            draft = self.draft()
            lt, dt = live.texts(), draft.texts()
            plan = self.live_plan(live, draft) if self.cfg.get('run_commands', True) and how == 'auto' else None
            reload_mode = how if how in ('update', 'restart') else self.cfg.get('supervisor_reload')
            stamp = time.strftime('%Y%m%d-%H%M%S')
            bdir = self.backup_dir / stamp
            n = 1
            while bdir.exists():
                n += 1
                bdir = self.backup_dir / f'{stamp}-{n}'
            log = []
            # 1. backup
            self.step('Taking a backup')
            bdir.mkdir(parents=True)
            manifest = {'ts': time.time(), 'user': user, 'files': {}, 'fs': self._draft.get('fs', []),
                        'undo': []}
            files = {str(self.cfg['mux_path']): (lt['mux'], dt['mux'])}
            for p in set(lt['sups']) | set(dt['sups']):
                files[p] = (lt['sups'].get(p), dt['sups'].get(p))
            for i, (path, (old, new)) in enumerate(sorted(files.items())):
                name = f'{i:02d}-{Path(path).name}'
                if old is not None:
                    (bdir / name).write_text(old, encoding='utf-8', errors='surrogateescape')
                manifest['files'][path] = {'backup': name if old is not None else None, 'existed': old is not None}
            os.chmod(bdir, 0o700)
            log.append(f'backup saved as {bdir.name}')
            if dry_run:
                return {'ok': True, 'backup': bdir.name, 'log': log, 'dry_run': True}
            # 2. filesystem ops (folders), recording undo steps
            if self._draft.get('fs'):
                self.step('Creating / moving folders')
            try:
                for op in self._draft.get('fs', []):
                    log += run_fs_op(op, manifest['undo'])
            except Exception as e:
                undo(manifest['undo'])
                (bdir / 'manifest.json').write_text(json.dumps(manifest, indent=1))
                return {'ok': False, 'message': f'Folder changes failed and were undone: {e}', 'log': log}
            # test-tone FIFOs exist before any encoder is started to read them
            from .tone import ensure_fifos
            log += ensure_fifos(draft)
            # 3. write files
            self.step('Writing the config files')
            written = []
            for path, (old, new) in files.items():
                if old == new:
                    continue
                if new is None:
                    continue
                atomic_write(path, new)
                written.append(path)
                log.append(f'wrote {path}')
            (bdir / 'manifest.json').write_text(json.dumps(manifest, indent=1))
            mux_changed = lt['mux'] != dt['mux']
            sup_changed = lt['sups'] != dt['sups']
            stop_ops = [op['name'] for op in self._draft.get('fs', []) if op.get('op') == 'stop_program']
            self._draft = None
            self._save_draft()
            self._layout_cache = None
            # 4. reload processes
            ok, msg = True, 'Applied.'
            live_done = False
            if plan and plan.get('live') and plan.get('mode') == 'reconfigure':
                # encoders first (new stations' encoders start), then the multiplexer switches over
                if sup_changed and reload_mode != 'restart':
                    self.step('Reloading supervisor: changed encoders restart')
                    try:
                        log += self.supervisor().update()
                    except Exception as e:
                        log.append(f'supervisor reload failed: {e}')
                    sup_changed = False
                if not sup_changed:
                    self.step('odr-dabmux loads the new config (no restart; a new layout is announced to receivers ~6 s ahead)')
                    rc = livectl.RemoteControl.from_project(live, self.cfg)
                    try:
                        res = livectl.wait_reconfigure(rc)
                    except Exception as e:
                        res = f'rejected: {e}'
                    if res == 'ok':
                        log.append('odr-dabmux switched to the new config without restarting')
                        live_done, mux_changed = True, False
                        msg = 'Applied live: odr-dabmux switched over without restarting.'
                    elif res.startswith('failed'):
                        log.append(f'odr-dabmux could not switch over ({res}); it restarts with the new config')
                    else:
                        log.append(f'odr-dabmux did not take the new config live ({res}); restarting it instead')
            elif plan and plan.get('live'):
                self.step('Changing it on air (no restart)')
                try:
                    log += self.send_live(Project.from_texts(live.root, live.mux_path, dt, settings=self.settings()),
                                          plan['commands'])
                    log.append('odr-dabmux was not restarted: ' + ('; '.join(plan['changes']) or 'nothing to change on air'))
                    live_done, mux_changed = True, False
                    msg = 'Applied live, without restarting odr-dabmux.'
                except Exception as e:
                    log.append(f'live change failed ({e}); restarting odr-dabmux instead')
            if how == 'none':
                log.append('files written only, as chosen: nothing was reloaded or restarted')
                msg = 'Files written. Nothing was restarted: reload encoders / odr-dabmux yourself.'
            elif self.cfg.get('run_commands', True):
                try:
                    if not live_done or sup_changed:
                        log += self.reload(sup_changed, mux_changed, live, mode=reload_mode)
                except Exception as e:
                    ok, msg = False, f'Files were written, but reloading failed: {e}'
                    log.append(msg)
            else:
                log.append('command execution is disabled in settings: restart encoders/odr-dabmux yourself')
            return {'ok': ok, 'message': msg, 'backup': bdir.name, 'log': log, 'stopped': stop_ops,
                    'mux_changed': mux_changed, 'live': live_done}

    def apply_change(self, fn, user: str = 'scheduler', summary: str = '', precheck=None) -> dict:
        """Apply one change on its own, leaving any unapplied draft alone.

        fn(project) changes the project as ops do. The draft a user is working on is set aside, the
        change goes on air from the live files, and then the same change is made to the draft too,
        so it neither gets applied early nor undoes the change on its next Apply. precheck(project)
        may return an error text to refuse the change before anything is written.
        """
        with self.lock:
            if self.progress.get('running'):
                return {'ok': False, 'message': 'An Apply or rollback is running.', 'log': []}
            stash = self._draft
            self._draft = None
            res = {'ok': False, 'message': 'not applied', 'log': []}
            try:
                self.edit(fn, user, summary)
                if self._draft is None:
                    res = {'ok': True, 'message': 'Already as scheduled: nothing to change.', 'log': [], 'live': True}
                else:
                    err = precheck(self.draft()) if precheck else None
                    if err:
                        self._draft = None
                        res = {'ok': False, 'message': err, 'log': []}
                    else:
                        self.begin('scheduled change')
                        try:
                            res = self.apply(user)
                        finally:
                            self.end()
            except Exception as e:
                self._draft = None
                res = {'ok': False, 'message': str(e), 'log': []}
            finally:
                if stash is not None:
                    if res.get('ok'):
                        try:
                            p = Project.from_texts(self.cfg['project_root'], self.cfg['mux_path'], stash['texts'],
                                                   settings=self.settings())
                            fn(p)
                            stash['texts'] = p.texts()
                        except Exception as e:
                            res.setdefault('log', []).append(f'the unapplied changes could not take this change too: {e}')
                        try:
                            stash['base'] = _hash_texts(self.live().texts())
                        except Exception:
                            pass
                        stash.setdefault('log', []).append({'ts': time.time(), 'user': user,
                                                            'summary': f'{summary} (already on air)'})
                    self._draft = stash
                    if not stash.get('fs') and self._is_noop(stash['texts']):
                        self._draft = None
                    self._save_draft()
            return res

    def reload(self, sup_changed: bool, mux_changed: bool, live: Optional[Project] = None,
               mode: Optional[str] = None) -> List[str]:
        log = []
        if (mode or self.cfg.get('supervisor_reload')) == 'restart':
            # restart the whole supervisor service: every encoder (and odr-dabmux, if supervisor runs it)
            # starts fresh with the new config
            if sup_changed or mux_changed:
                self.step('Restarting the supervisor service: every encoder and odr-dabmux restarts, this can take a minute')
                log += self.supervisor().restart_service()
                p = live or self.live()
                if mux_changed and p.dabmux_program() is None:
                    log += self.restart_dabmux(p)
            return log
        if sup_changed:
            self.step('Reloading supervisor: changed encoders restart')
            log += self.supervisor().update()
        if mux_changed:
            self.step('Restarting odr-dabmux')
            log += self.restart_dabmux(live)
        return log

    def restart_dabmux(self, project: Optional[Project] = None) -> List[str]:
        how = self.cfg.get('dabmux_restart', 'auto') or 'auto'
        if how == 'auto':
            p = project or self.live()
            prog = p.dabmux_program()
            if prog is None:
                return ['odr-dabmux is not run by these supervisor files: restart it yourself '
                        '(or pick how in Settings → Control).']
            how = 'supervisor:' + prog.program
        if how == 'none':
            return ['odr-dabmux restart is disabled in settings: restart it yourself.']
        kind, _, arg = how.partition(':')
        if kind == 'supervisor':
            self.supervisor().restart(arg)
            return [f'restarted {arg} (supervisor)']
        if kind == 'systemd':
            r = subprocess.run(['sudo', '-n', 'systemctl', 'restart', arg], capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise RuntimeError(f'systemctl restart {arg}: {(r.stderr or r.stdout).strip()}')
            return [f'restarted {arg} (systemd)']
        if kind == 'command':
            r = subprocess.run(arg, shell=True, capture_output=True, text=True, timeout=120)
            if r.returncode != 0:
                raise RuntimeError(f'{arg}: {(r.stderr or r.stdout).strip()}')
            return [f'ran {arg}']
        raise RuntimeError(f'unknown dabmux_restart setting {how}')

    # ---------------------------------------------------------------- backups
    def backups(self) -> List[dict]:
        out = []
        if not self.backup_dir.exists():
            return out
        for d in sorted(self.backup_dir.iterdir(), reverse=True):
            m = d / 'manifest.json'
            try:
                man = json.loads(m.read_text())
            except (FileNotFoundError, ValueError):
                continue
            out.append({'id': d.name, 'ts': man.get('ts'), 'user': man.get('user'), 'files': list(man['files']),
                        'fs': man.get('fs', []), 'rolled_back': man.get('rolled_back')})
        return out

    def rollback(self, backup_id: str, user: str = '') -> dict:
        with self.lock:
            bdir = self.backup_dir / backup_id
            if '/' in backup_id or not (bdir / 'manifest.json').exists():
                raise FileNotFoundError('no such backup')
            man = json.loads((bdir / 'manifest.json').read_text())
            log = []
            self.step('Restoring files and folders')
            live_before = self.live().texts() if self.configured else None
            undo(man.get('undo', []), log)
            for path, info in man['files'].items():
                if info.get('existed') and info.get('backup'):
                    atomic_write(path, (bdir / info['backup']).read_text(encoding='utf-8', errors='surrogateescape'))
                    log.append(f'restored {path}')
                elif not info.get('existed') and Path(path).exists():
                    Path(path).unlink()
                    log.append(f'removed {path} (did not exist before)')
            man['rolled_back'] = {'ts': time.time(), 'user': user}
            (bdir / 'manifest.json').write_text(json.dumps(man, indent=1))
            self._draft = None
            self._save_draft()
            ok, msg = True, f'Rolled back to the state before {backup_id}.'
            if self.cfg.get('run_commands', True):
                try:
                    after = self.live().texts()
                    log += self.reload(live_before is None or after['sups'] != live_before['sups'],
                                       live_before is None or after['mux'] != live_before['mux'])
                except Exception as e:
                    ok, msg = False, f'Files restored, but reloading failed: {e}'
            return {'ok': ok, 'message': msg, 'log': log}


# -------------------------------------------------------------------- filesystem operations
def run_fs_op(op: dict, undo_log: list) -> List[str]:
    kind = op.get('op')
    log = []
    if kind == 'mkdir':
        p = Path(op['path'])
        if not p.exists():
            p.mkdir(parents=True)
            undo_log.append({'op': 'rmdir', 'path': str(p)})
            log.append(f'created {p}')
        if op.get('owner'):
            # a folder a program writes to (odr-padenc deletes the slides it has sent)
            try:
                shutil.chown(p, user=op['owner'], group=op.get('group') or None)
                log.append(f'{p} belongs to {op["owner"]}')
            except (LookupError, PermissionError, OSError) as e:
                log.append(f'could not give {p} to {op["owner"]}: {e}')
    elif kind == 'touch':
        p = Path(op['path'])
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.touch()
            undo_log.append({'op': 'rm', 'path': str(p)})
            log.append(f'created {p}')
    elif kind == 'archive':
        src = Path(op['path'])
        if src.exists():
            dst = Path(op['to'])
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            undo_log.append({'op': 'move', 'from': str(dst), 'to': str(src)})
            log.append(f'archived {src} → {dst}')
        else:
            log.append(f'{src} does not exist, nothing to archive')
    elif kind == 'move_many':
        moves = [(Path(m['from']), Path(m['to'])) for m in op['moves']]
        stamp = f'.mmtmp-{int(time.time())}-{os.getpid()}'
        staged = []
        # phase 1: everything to a temporary name, so P10->P09 and P09->P08 never collide
        for src, dst in moves:
            if src.exists():
                tmp = src.with_name(src.name + stamp)
                src.rename(tmp)
                undo_log.append({'op': 'move', 'from': str(tmp), 'to': str(src)})
                staged.append((tmp, dst, src))
            else:
                log.append(f'{src} does not exist, skipped')
        for tmp, dst, src in staged:
            if dst.exists():
                raise RuntimeError(f'{dst} already exists; not overwriting it')
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp.rename(dst)
            undo_log.append({'op': 'move', 'from': str(dst), 'to': str(tmp)})
            log.append(f'moved {src} → {dst}')
    elif kind == 'mkfifo':
        p = Path(op['path'])
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            os.mkfifo(p, 0o664)
            undo_log.append({'op': 'rm', 'path': str(p)})
            log.append(f'created FIFO {p}')
    elif kind == 'stop_program':
        log.append(f'{op["name"]} will be stopped by supervisor update')
    elif kind == 'write':
        p = Path(op['path'])
        old = p.read_bytes() if p.exists() else None
        atomic_write(p, op['text'])
        undo_log.append({'op': 'restore', 'path': str(p), 'text': None if old is None else old.decode('utf-8', 'surrogateescape')})
        log.append(f'wrote {p}')
    return log


def undo(steps: list, log: Optional[list] = None):
    log = log if log is not None else []
    for st in reversed(steps):
        try:
            if st['op'] == 'move':
                if Path(st['from']).exists() and not Path(st['to']).exists():
                    Path(st['to']).parent.mkdir(parents=True, exist_ok=True)
                    Path(st['from']).rename(st['to'])
                    log.append(f'moved {st["from"]} back to {st["to"]}')
            elif st['op'] == 'rmdir':
                try:
                    Path(st['path']).rmdir()
                    log.append(f'removed {st["path"]}')
                except OSError:
                    log.append(f'kept {st["path"]} (not empty)')
            elif st['op'] == 'rm':
                p = Path(st['path'])
                if p.exists() and p.stat().st_size == 0:
                    p.unlink()
            elif st['op'] == 'restore':
                if st['text'] is None:
                    Path(st['path']).unlink(missing_ok=True)
                else:
                    atomic_write(st['path'], st['text'])
        except OSError as e:
            log.append(f'undo step {st} failed: {e}')
    return log
