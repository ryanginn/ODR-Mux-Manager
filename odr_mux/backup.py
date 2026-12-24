"""Whole-setup backup: one .zip with the mux and supervisor files, the manager's own settings and
rules (dynamic PTY, schedule), and optionally users, stream keys and PAD content (DLS, slides).

Restoring on a server that already has a mux puts the config files into the draft, so they are
reviewed and applied like any other change (backup, live reconfigure, rollback). On a new server
the files are written into an empty folder and imported.
"""
from __future__ import annotations

import io
import json
import os
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional

from . import __version__
from .config import atomic_write
from .secrets import MASK, has_secret, mask

FORMAT = 'odr-mux-manager-backup'
VERSION = 1
MAX_MEMBERS = 5000
MAX_TOTAL = 200 * 1024 * 1024      # uncompressed
MAX_TEXT = 8 * 1024 * 1024         # one config file
PAD_EXT = {'.jpg', '.jpeg', '.png', '.dls', '.txt'}
PAD_MAX_FILE = 4 * 1024 * 1024
OUTSIDE = '_outside'


class BackupError(ValueError):
    pass


def _rel(root: Path, path: str, i: int) -> str:
    """Path of a config file inside the archive: relative to the mux folder, or under _outside/."""
    try:
        r = Path(os.path.realpath(path)).relative_to(os.path.realpath(root))
        return str(PurePosixPath(*r.parts))
    except ValueError:
        return f'{OUTSIDE}/{i:02d}-{Path(path).name}'


def _pad_files(project) -> List[Path]:
    """DLS files and slides of local encoders that live inside the mux folder."""
    root = Path(os.path.realpath(project.root))
    out = []
    for s in project.stations():
        enc = s.get('encoder') or {}
        cands = [Path(p) for p in (enc.get('dls_files') or []) if p]
        d = enc.get('slide_dir')
        if d and os.path.isdir(d):
            try:
                cands += sorted(Path(d).iterdir())[:500]
            except OSError:
                pass
        for c in cands:
            try:
                rp = Path(os.path.realpath(c))
                rp.relative_to(root)
            except (ValueError, OSError):
                continue
            if rp.suffix.lower() in PAD_EXT and rp.is_file() and not rp.name.startswith('.') \
                    and rp.stat().st_size <= PAD_MAX_FILE and rp not in out:
                out.append(rp)
    return out


def export(ws, cfg: dict, settings_keys, *, keys=False, users=False, pad=False,
           dynpty: Optional[dict] = None, schedule: Optional[dict] = None, user_rows=None,
           nowplaying: Optional[dict] = None, nowplaying_dir: Optional[Path] = None,
           watchdog: Optional[dict] = None) -> bytes:
    """The live setup as a zip (bytes). Stream keys are masked unless `keys`."""
    live = ws.live()
    root = Path(cfg['project_root'])
    texts = live.texts()
    put = (lambda t: t) if keys else mask
    buf = io.BytesIO()
    man = {'format': FORMAT, 'version': VERSION, 'app_version': __version__, 'created': time.time(),
           'ensemble': live.ensemble().get('label') or '', 'stations': len(live.stations()),
           'project_root': str(root), 'includes': {'keys': bool(keys), 'users': bool(users), 'pad': bool(pad)}}
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        rel = _rel(root, str(cfg['mux_path']), 0)
        man['mux'] = {'path': str(cfg['mux_path']), 'rel': rel}
        z.writestr('config/' + rel, put(texts['mux']))
        man['supervisor'] = []
        for i, (path, text) in enumerate(sorted(texts['sups'].items()), 1):
            rel = _rel(root, path, i)
            man['supervisor'].append({'path': path, 'rel': rel})
            z.writestr('config/' + rel, put(text))
        if dynpty:
            z.writestr('state/dynpty.json', json.dumps(dynpty, indent=1))
        if schedule and schedule.get('events'):
            z.writestr('state/schedule.json', json.dumps({'events': schedule['events']}, indent=1))
        if nowplaying:
            confs = {}
            for sid, c in nowplaying.items():
                c = json.loads(json.dumps(c))
                if not keys and isinstance(c.get('source'), dict) and c['source'].get('password'):
                    c['source']['password'] = ''       # left out: the one on the target server is kept
                confs[sid] = c
            z.writestr('state/nowplaying.json', json.dumps(confs, indent=1))
            # logos, the between-songs slide and the carousel (not the slide fonts: those are licensed)
            if nowplaying_dir and Path(nowplaying_dir).is_dir():
                base = Path(nowplaying_dir)
                for f in sorted(base.rglob('*')):
                    if f.is_file() and not f.name.startswith('.') and f.relative_to(base).parts[0] in nowplaying:
                        z.write(str(f), 'state/nowplaying/' + str(PurePosixPath(*f.relative_to(base).parts)))
        if watchdog and (watchdog.get('helpers') or watchdog.get('enabled') is False):
            z.writestr('state/watchdog.json', json.dumps({k: watchdog.get(k) for k in ('enabled', 'nodata_secs', 'helpers')}, indent=1))
        z.writestr('state/settings.json', json.dumps({k: cfg.get(k) for k in settings_keys}, indent=1))
        if users and user_rows is not None:
            z.writestr('state/users.json', json.dumps(user_rows, indent=1))
        if pad:
            man['pad'] = []
            for f in _pad_files(live):
                r = str(PurePosixPath(*f.relative_to(os.path.realpath(root)).parts))
                z.write(str(f), 'pad/' + r)
                man['pad'].append(r)
        z.writestr('backup.json', json.dumps(man, indent=1))
    return buf.getvalue()


# ------------------------------------------------------------------ reading
def _safe(name: str) -> bool:
    p = PurePosixPath(name)
    return bool(name) and '\\' not in name and not p.is_absolute() and '..' not in p.parts and '\x00' not in name


class Archive:
    def __init__(self, data: bytes):
        try:
            self.z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise BackupError('This is not a backup file (not a zip).')
        infos = self.z.infolist()
        if len(infos) > MAX_MEMBERS:
            raise BackupError('The backup has too many files.')
        if sum(i.file_size for i in infos) > MAX_TOTAL:
            raise BackupError('The backup is too big.')
        for i in infos:
            if not _safe(i.filename):
                raise BackupError(f'Unsafe file name in the backup: {i.filename!r}')
        self.names = {i.filename for i in infos}
        try:
            self.man = json.loads(self.z.read('backup.json'))
        except (KeyError, ValueError):
            raise BackupError('This zip is not an ODR Mux Manager backup (no backup.json).')
        if self.man.get('format') != FORMAT:
            raise BackupError('This zip is not an ODR Mux Manager backup.')
        if int(self.man.get('version') or 0) > VERSION:
            raise BackupError('This backup was made by a newer ODR Mux Manager: update this one first.')
        for f in [self.man.get('mux') or {}] + list(self.man.get('supervisor') or []):
            if not _safe(str(f.get('rel', ''))) or 'config/' + f['rel'] not in self.names:
                raise BackupError('The backup is incomplete (a config file is missing).')

    def text(self, name: str) -> str:
        info = self.z.getinfo(name)
        if info.file_size > MAX_TEXT:
            raise BackupError(f'{name} is too big.')
        return self.z.read(name).decode('utf-8', errors='surrogateescape')

    def json(self, name: str):
        if name not in self.names:
            return None
        try:
            return json.loads(self.text(name))
        except ValueError:
            raise BackupError(f'{name} in the backup is damaged.')

    def summary(self) -> dict:
        m = self.man
        n_masked = sum(self.text('config/' + f['rel']).count(MASK)
                       for f in [m['mux']] + list(m.get('supervisor') or []))
        sched = self.json('state/schedule.json') or {}
        return {'created': m.get('created'), 'app_version': m.get('app_version'), 'ensemble': m.get('ensemble'),
                'stations': m.get('stations'), 'project_root': m.get('project_root'),
                'mux': m['mux']['rel'], 'supervisor': [f['rel'] for f in m.get('supervisor') or []],
                'includes': m.get('includes') or {}, 'masked_keys': n_masked,
                'dynpty': len(self.json('state/dynpty.json') or {}),
                'schedule': len(sched.get('events') or []),
                'users': len(self.json('state/users.json') or []),
                'pad': len(m.get('pad') or []), 'settings': 'state/settings.json' in self.names,
                'nowplaying': len(self.json('state/nowplaying.json') or {}),
                'watchdog': len((self.json('state/watchdog.json') or {}).get('helpers') or {})}


# ------------------------------------------------------------------ restoring
def _reroot(text: str, old_root: str, new_root: str) -> str:
    if not old_root or old_root == new_root:
        return text
    return text.replace(old_root.rstrip('/') + '/', new_root.rstrip('/') + '/')


def _unmask(text: str, known: Dict[str, str]):
    """Put back stream keys masked in the backup, from lines with the same masked form here."""
    if MASK not in text:
        return text, 0
    out, missing = [], 0
    for line in text.splitlines(True):
        if MASK in line:
            real = known.get(line.rstrip('\r\n'))
            if real is not None:
                line = real + line[len(line.rstrip('\r\n')):]
            else:
                missing += line.count(MASK)
        out.append(line)
    return ''.join(out), missing


def _known_secrets(texts: List[str]) -> Dict[str, str]:
    known = {}
    for t in texts:
        for line in t.splitlines():
            if has_secret(line):
                known.setdefault(mask(line), line)
    return known


def plan_files(arc: Archive, root: str, current: Optional[dict]) -> dict:
    """Where each config file of the backup goes: {'mux': path, 'sups': {rel: path or None}}.
    `current` = the live project's texts here (None on a new server)."""
    root = str(root).rstrip('/') or '/'
    m = arc.man
    if current is not None:
        out = {'mux': current['mux_path'], 'sups': {}}
        here = list(current['sups'])
        by_rel = {}
        for p in here:
            try:
                by_rel[str(PurePosixPath(*Path(os.path.realpath(p)).relative_to(os.path.realpath(root)).parts))] = p
            except ValueError:
                pass
        by_name = {}
        for p in here:
            by_name.setdefault(Path(p).name, []).append(p)
        used = set()
        for f in m.get('supervisor') or []:
            rel = f['rel']
            name = rel.split('/')[-1].split('-', 1)[-1] if rel.startswith(OUTSIDE + '/') else Path(rel).name
            p = by_rel.get(rel)
            if p is None and len(by_name.get(name, [])) == 1:
                p = by_name[name][0]
            if p in used:
                p = None
            if p:
                used.add(p)
            out['sups'][rel] = p
        return out
    out = {'mux': os.path.join(root, m['mux']['rel']), 'sups': {}}
    for f in m.get('supervisor') or []:
        rel = f['rel']
        if rel.startswith(OUTSIDE + '/'):
            rel = 'supervisor/' + rel.split('/')[-1].split('-', 1)[-1]
        out['sups'][f['rel']] = os.path.join(root, rel)
    return out


def restore_texts(arc: Archive, root: str, current: Optional[dict]):
    """(texts for the project here, plan, notes). Paths of the old mux folder are moved to `root`."""
    m = arc.man
    plan = plan_files(arc, root, current)
    known = _known_secrets([current['texts']['mux']] + list(current['texts']['sups'].values())) if current else {}
    notes, missing = [], 0
    mux, n = _unmask(_reroot(arc.text('config/' + m['mux']['rel']), m.get('project_root'), root), known)
    missing += n
    sups = dict(current['texts']['sups']) if current else {}
    for f in m.get('supervisor') or []:
        dest = plan['sups'].get(f['rel'])
        if not dest:
            notes.append(f'{f["rel"]}: no matching supervisor file here, left out '
                         f'(add it to Settings → Supervisor files first to restore it)')
            continue
        t, n = _unmask(_reroot(arc.text('config/' + f['rel']), m.get('project_root'), root), known)
        missing += n
        sups[dest] = t
    if m.get('project_root') and m['project_root'].rstrip('/') != str(root).rstrip('/'):
        notes.append(f'paths under {m["project_root"]} were changed to {root}')
    if missing:
        notes.append(f'{missing} stream key{"s" if missing != 1 else ""} could not be filled in from this server: '
                     f'enter {"them" if missing != 1 else "it"} again on the stations (they show •••)')
    texts = {'mux': mux, 'sups': sups, 'parked': (current or {}).get('texts', {}).get('parked') or {}}
    return texts, plan, notes


def restore_pad(arc: Archive, root: str) -> List[str]:
    log = []
    rootp = Path(os.path.realpath(root))
    for rel in arc.man.get('pad') or []:
        name = 'pad/' + str(rel)
        if not _safe(str(rel)) or name not in arc.names:
            continue
        dest = Path(os.path.join(str(rootp), rel))
        try:
            Path(os.path.realpath(dest.parent)).relative_to(rootp)
        except ValueError:
            continue
        if dest.suffix.lower() not in PAD_EXT:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name('.' + dest.name + '.restore')
        tmp.write_bytes(arc.z.read(name))
        os.chmod(tmp, 0o644)
        os.replace(tmp, dest)
        log.append(f'wrote {dest}')
    return log


def write_new(texts: dict, plan: dict) -> List[str]:
    """New server: write the config files (none may exist yet)."""
    paths = [plan['mux']] + list(texts['sups'])
    for p in paths:
        if os.path.exists(p):
            raise BackupError(f'{p} already exists: pick an empty folder.')
    log = []
    atomic_write(plan['mux'], texts['mux'], mode=0o644)
    log.append(f'wrote {plan["mux"]}')
    for p, t in texts['sups'].items():
        atomic_write(p, t, mode=0o644)
        log.append(f'wrote {p}')
    return log


def restore_nowplaying(arc: Archive, nowplaying) -> List[str]:
    """Now-playing settings and pictures. A password left out of the backup keeps the one set here."""
    import re
    confs = arc.json('state/nowplaying.json') or {}
    have = nowplaying.configs()
    n = 0
    for sid, c in confs.items():
        if not isinstance(c, dict) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', str(sid)):
            continue
        src = c.get('source')
        if isinstance(src, dict) and not src.get('password'):
            src['password'] = ((have.get(sid) or {}).get('source') or {}).get('password', '')
        nowplaying.put(str(sid), c)
        n += 1
    files = 0
    base = Path(nowplaying.dir).resolve()
    for name in sorted(arc.names):
        if not name.startswith('state/nowplaying/') or name.endswith('/'):
            continue
        rel = PurePosixPath(name).relative_to('state/nowplaying')
        if rel.parts[0] not in confs:
            continue
        dst = (base / Path(*rel.parts)).resolve()
        if base not in dst.parents:
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        info = arc.z.getinfo(name)
        if info.file_size > 8 * 1024 * 1024:
            continue
        dst.write_bytes(arc.z.read(name))
        files += 1
    for sid in confs:
        nowplaying._invalidate(str(sid))
    return [f'now playing restored ({n} station{"" if n == 1 else "s"}, {files} picture{"" if files == 1 else "s"})']


def restore_watchdog(arc: Archive, wd) -> List[str]:
    got = arc.json('state/watchdog.json') or {}
    helpers = {str(k): v for k, v in (got.get('helpers') or {}).items() if isinstance(v, dict)}
    with wd.lock:
        d = wd.load()
        d['helpers'] = helpers
        if isinstance(got.get('enabled'), bool):
            d['enabled'] = got['enabled']
        if isinstance(got.get('nodata_secs'), (int, float)):
            d['nodata_secs'] = got['nodata_secs']
        wd._save(d)
    return [f'process watchdog restored ({len(helpers)} helper program{"" if len(helpers) == 1 else "s"})']
