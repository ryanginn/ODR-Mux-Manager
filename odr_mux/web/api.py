"""JSON API."""
from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path

from flask import Blueprint, current_app, g, jsonify, make_response, request, send_file

from .. import __version__, capabilities, checker, config as cfgmod, db, ops, renumber, security
from ..cu import TOTAL_CU, UEP_TABLE, MP2_BITRATES_48K, MP2_BITRATES_24K
from ..encoders import Args, tool_of
from ..infofile import parse_int
from .. import linkage
from ..project import Project, merge_json, find_mux_files, find_supervisor_files
from ..secrets import mask, has_secret, unmask
from . import (ApiError, COOKIE, ROLES, allowed_stations, audit, client_ip, current_user, is_editor, is_viewer,
               json_body, require)

bp = Blueprint('api', __name__)
USERNAME_RE = re.compile(r'^[A-Za-z0-9._@-]{3,64}$')
SECTIONS = {'linking', 'frequency_information', 'other-services', 'outputs', 'general', 'remotecontrol',
            'ensemble.announcements'}


def cfg():
    return current_app.config['CFG']


def ws():
    return current_app.config['WS']


def mon():
    return current_app.config['MON']


def _str(data, key, maxlen, required=False, label=None):
    v = data.get(key, '')
    if v is None:
        v = ''
    if not isinstance(v, str):
        raise ApiError(f'{label or key} must be text.')
    v = v.strip()
    if required and not v:
        raise ApiError(f'{label or key} is required.')
    if len(v) > maxlen:
        raise ApiError(f'{label or key} is too long (max {maxlen}).')
    return v


def _need_project():
    if not ws().configured:
        raise ApiError('No mux has been imported yet. An administrator must pick the mux folder first.', 409)


def _edit(fn, summary):
    _need_project()
    try:
        res = ws().edit(fn, current_user()['username'], summary)
    except (ops.OpError, renumber.RenumberError, ValueError) as e:
        raise ApiError(str(e))
    audit('edit', summary)
    return res


def _station_edit(sid, fn, summary, component=None):
    """_edit for one station's pages: an off-air station is edited where it is kept.
    With `component`, the station is the one holding that component."""
    def wrap(p):
        key = sid
        if component and p.component(component) is None:
            key = ops.offair_holder(p, 'components', component)
        if key and p.station(key) is None and ops.is_off_air(p, key):
            return ops.edit_off_air(p, key, fn)
        return fn(p)
    return _edit(wrap, summary)


def _draft_for(sid):
    """(draft, off_air): the draft with an off-air station `sid` shown as on air, for reading it."""
    p = ws().draft()
    if p.station(sid) is None and ops.is_off_air(p, sid):
        ops.put_on_air(p, sid, check=False)
        return p, True
    return p, False


# ===================================================================== auth
def _set_cookie(resp, token, hours):
    resp.set_cookie(COOKIE, token, max_age=int(hours * 3600), httponly=True, samesite='Strict',
                    secure=request.is_secure, path='/')


def _user_public(u):
    return {'id': u['id'], 'username': u['username'], 'display_name': u['display_name'], 'role': u['role'],
            'must_change_pw': bool(u['must_change_pw'])}


def setup_token_path():
    return os.path.join(cfg()['state_dir'], 'setup-token')


def users_exist():
    return db.q1('SELECT 1 AS x FROM users LIMIT 1') is not None


def mux_display_name():
    try:
        if ws().configured:
            return ws().live().mux.get('ensemble.label', '') or ''
    except Exception:
        pass
    return ''


@bp.get('/api/state')
def state():
    u = current_user()
    pend = cfgmod.startup_pending(cfg()) if False else None
    return jsonify(version=__version__, setup_required=not users_exist(),
                   user=_user_public(u) if u else None, csrf=u['csrf'] if u else None,
                   configured=ws().configured, mux_name=mux_display_name())


@bp.post('/api/setup')
def setup():
    if not security.setup_limiter.hit(client_ip()):
        raise ApiError('Too many attempts - wait 15 minutes.', 429)
    if users_exist():
        raise ApiError('Setup has already been completed.', 409)
    data = json_body()
    try:
        with open(setup_token_path()) as f:
            expected = f.read().strip()
    except OSError:
        raise ApiError('No setup token found. Run: sudo odr-mux-manager setup-token', 403)
    token = data.get('token', '')
    import hmac
    if not isinstance(token, str) or not expected or not hmac.compare_digest(token.strip(), expected):
        db.audit(None, client_ip(), 'setup.bad_token')
        raise ApiError('Setup token is incorrect.', 403)
    username = _str(data, 'username', 64, True, 'Username')
    if not USERNAME_RE.match(username):
        raise ApiError('Username may contain letters, digits and . _ @ - (3-64 characters).')
    pw = data.get('password', '')
    problem = security.password_problem(pw, username)
    if problem:
        raise ApiError(problem)
    uid = db.x('INSERT INTO users(username, display_name, pw_hash, role, created_at) VALUES (?,?,?,?,?)',
               (username, _str(data, 'display_name', 64) or username, security.hash_password(pw), 'admin', time.time()))
    try:
        os.remove(setup_token_path())
    except OSError:
        pass
    db.audit({'user_id': uid, 'username': username}, client_ip(), 'setup.admin_created', username)
    return _login_response(uid)


def _login_response(uid):
    hours = int(cfg().get('session_hours') or 12)
    token, _ = security.create_session(uid, client_ip(), request.headers.get('User-Agent'), hours)
    db.x('UPDATE users SET last_login = ?, failed_logins = 0, locked_until = 0 WHERE id = ?', (time.time(), uid))
    resp = make_response(jsonify(ok=True))
    _set_cookie(resp, token, hours)
    return resp


@bp.post('/api/login')
def login():
    if not security.login_limiter.hit(client_ip()):
        raise ApiError('Too many login attempts from your address - wait 15 minutes.', 429)
    data = json_body()
    username, password = data.get('username', ''), data.get('password', '')
    if not isinstance(username, str) or not isinstance(password, str) or len(password) > security.MAX_PASSWORD_LEN:
        raise ApiError('Invalid username or password.', 401)
    u = db.q1('SELECT * FROM users WHERE username = ?', (username.strip(),))
    if not u:
        security.dummy_verify(password)
        db.audit(None, client_ip(), 'login.failed', username[:64])
        raise ApiError('Invalid username or password.', 401)
    if u['locked_until'] > time.time():
        security.dummy_verify(password)
        raise ApiError('Account temporarily locked after repeated failures - try again later.', 429)
    if not security.verify_password(password, u['pw_hash']) or u['disabled']:
        fails = u['failed_logins'] + 1
        locked = time.time() + security.LOCKOUT_SECONDS if fails >= security.LOCKOUT_THRESHOLD else 0
        db.x('UPDATE users SET failed_logins = ?, locked_until = ? WHERE id = ?', (0 if locked else fails, locked, u['id']))
        db.audit({'user_id': u['id'], 'username': u['username']}, client_ip(), 'login.failed', u['username'])
        raise ApiError('Invalid username or password.', 401)
    db.audit({'user_id': u['id'], 'username': u['username']}, client_ip(), 'login', u['username'])
    return _login_response(u['id'])


@bp.post('/api/logout')
def logout():
    if g.session_token:
        security.destroy_session(g.session_token)
    resp = make_response(jsonify(ok=True))
    resp.delete_cookie(COOKIE, path='/')
    return resp


@bp.post('/api/account/password')
@require()
def change_password():
    data = json_body()
    u = db.q1('SELECT * FROM users WHERE id = ?', (current_user()['id'],))
    if not security.verify_password(data.get('current', '') or '', u['pw_hash']):
        raise ApiError('Current password is incorrect.', 403)
    problem = security.password_problem(data.get('new', ''), u['username'])
    if problem:
        raise ApiError(problem)
    if data['new'] == data.get('current'):
        raise ApiError('New password must differ from the current one.')
    db.x('UPDATE users SET pw_hash = ?, must_change_pw = 0 WHERE id = ?', (security.hash_password(data['new']), u['id']))
    security.destroy_user_sessions(u['id'], except_token=g.session_token)
    audit('account.password_changed', u['username'])
    return jsonify(ok=True)


@bp.patch('/api/account')
@require()
def update_account():
    data = json_body()
    db.x('UPDATE users SET display_name = ? WHERE id = ?', (_str(data, 'display_name', 64), current_user()['id']))
    return jsonify(ok=True)


# ===================================================================== public views
def _station_public(s: dict, u, reveal=False) -> dict:
    """Mask secrets; strip technical detail for station-scoped users."""
    s = dict(s)
    enc = dict(s['encoder']) if s.get('encoder') else None
    if enc:
        enc['input_has_secret'] = has_secret(enc.get('input') or '')
        if not reveal:
            enc['input'] = mask(enc.get('input'))
            enc['outputs'] = [{**o, 'uri': mask(o['uri'])} for o in enc.get('outputs', [])]
        s['encoder'] = enc
    if not reveal and s.get('inputuri'):
        s['inputuri'] = mask(s['inputuri'])
    if u['role'] == 'station':
        return {k: s.get(k) for k in ('id', 'label', 'shortlabel', 'kind', 'codec', 'bitrate', 'position', 'feed',
                                      'audio_program', 'pad_program')} | {
            'encoder': {k: (enc or {}).get(k) for k in ('codec', 'sleep')} if enc else None}
    return s


def _filter(stations, u):
    allowed = allowed_stations(u)
    if allowed is None:
        return stations
    return [s for s in stations if s['id'] in allowed]


@bp.get('/api/overview')
@require()
def overview():
    """Main page data: ensemble, CU (live + draft), stations, draft state, issue counts."""
    u = current_user()
    if not ws().configured:
        return jsonify(configured=False)
    live = ws().live()
    draft = ws().draft() if ws().has_draft() else live
    sts = _filter(live.stations(), u)
    out = {'configured': True, 'ensemble': {k: live.ensemble().get(k) for k in ('label', 'shortlabel', 'id', 'ecc')},
           'cu_total': TOTAL_CU, 'cu_used': live.cu_used(), 'cu_draft': draft.cu_used(),
           'stations': [_station_public(s, u) for s in sts]}
    if is_viewer(u):
        try:
            pos = ws().cu_positions()
        except Exception:
            pos = {'live': {}}
        out['cu_segments'] = [{'id': s['id'], 'label': s['label'], 'shortlabel': s.get('shortlabel'), 'cu': s['cu'], 'kind': s['kind'],
                               'codec': s['codec'], 'protection': s['protection'], 'bitrate': s['bitrate'],
                               'start': pos['live'].get(s['subchannel_uid']),
                               'pinned': s['subchannel'].get('startaddress')}
                              for s in live.stations()]
        out['cu_segments_draft'] = [{'id': s['id'], 'label': s['label'], 'cu': s['cu'], 'kind': s['kind'],
                                     'start': (pos.get('draft') or {}).get(s['subchannel_uid'])}
                                    for s in draft.stations()]
        out['cu_measured'] = pos.get('measured', False)
        out['draft'] = ws().draft_info()
        issues = checker.check(draft, check_fs=cfg().get('check_fs', True), manager_port=cfg().get('port'))
        out['issues'] = {k: sum(1 for i in issues if i['severity'] == k) for k in ('error', 'warning', 'info')}
        out['mux_path'] = str(live.mux_path)
    return jsonify(out)


# ===================================================================== CU map (positions)
def _cu_map(p, positions=None) -> dict:
    """Where each subchannel of `p` sits now (on air) and after Apply, and which ones move.
    `positions` {subchannel uid: '' | 'end' | CU} changes fixed positions first (preview)."""
    if positions:
        if not isinstance(positions, dict):
            raise ApiError('positions must be an object.')
        for uid, v in positions.items():
            sc = p.subchannel(uid)
            if sc is None:
                raise ApiError(f'Subchannel {uid} not found.', 404)
            try:
                ops.set_start_address(sc, v)
            except ops.OpError as e:
                raise ApiError(f'{uid}: {e}')
    live = ws().live()
    by_sub = {s['subchannel_uid']: s for s in p.stations()}
    live_by_sub = {s['subchannel_uid']: s for s in live.stations()}
    on_air = ws().on_air_layout(live)
    try:
        before = {k: v[0] for k, v in (on_air or live.cu_layout()).items()}
    except ValueError:
        before = {}
    out = {'total': TOTAL_CU, 'measured': bool(on_air), 'error': None, 'moves': [], 'subchannels': []}
    try:
        after = {k: v[0] for k, v in p.cu_layout(before if on_air else None).items()}
    except ValueError as e:
        after, out['error'] = {}, str(e)
    for sc in p.subchannels():
        s = by_sub.get(sc.key) or {}
        try:
            pin = p.fixed_start(sc)
        except ValueError:
            pin = None
        out['subchannels'].append({
            'uid': sc.key, 'station': s.get('id'), 'label': s.get('label') or sc.key, 'shortlabel': s.get('shortlabel'),
            'kind': s.get('kind') or 'data', 'cu': p.subch_cu(sc), 'pinned': '' if pin is None else str(pin),
            'start': after.get(sc.key), 'live_start': before.get(sc.key), 'on_air': sc.key in live_by_sub})
        if sc.key in before and sc.key in after and before[sc.key] != after[sc.key]:
            out['moves'].append({'uid': sc.key, 'label': s.get('label') or sc.key, 'from': before[sc.key], 'to': after[sc.key]})
    out['used'] = sum(x['cu'] for x in out['subchannels'])
    return out


@bp.get('/api/cu-map')
@require('viewer')
def cu_map():
    _need_project()
    out = _cu_map(ws().draft())
    if out['measured']:
        out['positions_supported'] = True        # only the manager's odr-dabmux reports its layout
    else:
        from ..livectl import RCError, RemoteControl
        try:
            rc = RemoteControl.from_project(ws().live(), cfg())
            if rc is not None:
                rc.timeout = 1.0
            out['positions_supported'] = bool(rc.features().get('layout')) if rc is not None else None
        except (RCError, OSError, RuntimeError):
            out['positions_supported'] = None
    out['draft'] = ws().draft_info().get('pending', False)
    return jsonify(out)


@bp.post('/api/cu-map/preview')
@require('editor')
def cu_map_preview():
    _need_project()
    return jsonify(_cu_map(ws().draft(), json_body().get('positions') or {}))


@bp.put('/api/cu-map')
@require('editor')
def cu_map_save():
    _need_project()
    positions = json_body().get('positions') or {}
    if not isinstance(positions, dict) or not positions:
        raise ApiError('Nothing to change.')
    check = _cu_map(ws().draft(), positions)
    if check['error']:
        raise ApiError(check['error'])

    def fn(p):
        for uid, v in positions.items():
            sc = p.subchannel(uid)
            if sc is None:
                raise ops.OpError(f'Subchannel {uid} not found.')
            ops.set_start_address(sc, v)
        return []
    _edit(fn, 'CU positions: ' + ', '.join(f'{k}={v or "auto"}' for k, v in positions.items()))
    return cu_map()


@bp.get('/api/monitor')
@require()
def monitor_snapshot():
    u = current_user()
    snap = mon().get() if mon() else {'stations': {}}
    allowed = allowed_stations(u)
    st = {k: v for k, v in snap.get('stations', {}).items() if allowed is None or k in allowed}
    out = {'ts': snap.get('ts'), 'stations': st}
    if is_viewer(u):
        out['dabmux'] = snap.get('dabmux')
        out['supervisor'] = snap.get('supervisor')
        out['onair'] = snap.get('onair')
    if u['role'] == 'station':
        for v in st.values():
            v.pop('stats_error', None)
            v.pop('buffer', None)
    return jsonify(out)


_ANN_CACHE = {'ts': 0, 'rows': None}


def _active_announcements(live) -> dict:
    """{subchannel uid: [cluster names switched on]} from the running mux (cached 3 s; {} when unknown)."""
    from ..livectl import RCError, RemoteControl
    now = time.time()
    if now - _ANN_CACHE['ts'] < 3 and _ANN_CACHE['rows'] is not None:
        return _ANN_CACHE['rows']
    rows = {}
    clusters = _clusters(live)
    if clusters:
        try:
            rc = RemoteControl.from_project(live, cfg())
            if rc is not None:
                rc.timeout = 1.0
                for c in clusters:
                    if rc.get(c.key, 'active').strip() in ('1', 'true'):
                        rows.setdefault(c.get('subchannel'), []).append(c.key)
        except (RCError, OSError, RuntimeError):
            rows = {}
    _ANN_CACHE.update(ts=now, rows=rows)
    return rows


@bp.get('/api/dashboard')
@require()
def dashboard():
    """One-screen summary for phones: every station's state, PTY, announcement and levels."""
    from ..dynpty import PTY_NAMES
    _need_project()
    u = current_user()
    live = ws().live()
    allowed = allowed_stations(u)
    snap = mon().get() if mon() else {'stations': {}}
    d = dyn()
    dstat = d.status if d else {}
    ann = _active_announcements(live)
    rows = []
    for s in live.stations():
        if allowed is not None and s['id'] not in allowed:
            continue
        m = snap.get('stations', {}).get(s['id']) or {}
        ds = dstat.get(s['id']) or {}
        pty = parse_int(((s.get('service') or {}).get('pty')), None)
        if ds.get('on_air') is not None and not ds.get('error'):
            pty = ds['on_air']
        alerts = m.get('alerts') or []
        state = 'error' if any(a.get('sev') == 'error' for a in alerts) else \
            'warning' if alerts else 'ok' if m else 'unknown'
        dls = m.get('dls')
        rows.append({'id': s['id'], 'label': s['label'], 'shortlabel': s.get('shortlabel'), 'kind': s['kind'],
                     'codec': s.get('codec'), 'bitrate': s.get('bitrate'), 'cu': s['cu'], 'feed': s.get('feed'),
                     'state': state, 'alerts': [{'sev': a.get('sev'), 'msg': a.get('msg')} for a in alerts],
                     'levels': m.get('levels'), 'audio': (m.get('audio') or {}).get('state'),
                     'pty': pty, 'pty_name': PTY_NAMES[pty] if isinstance(pty, int) and 0 <= pty < 32 else None,
                     'pty_pending': ds.get('pending'), 'dynamic_pty': bool(ds),
                     'announcement': ann.get(s['subchannel_uid']) or [],
                     'dls': (dls or {}).get('text') if isinstance(dls, dict) else dls})
    out = {'ts': time.time(), 'ensemble': live.ensemble().get('label') or '', 'stations': rows}
    if is_viewer(u):
        out.update(cu_used=live.cu_used(), cu_total=TOTAL_CU, dabmux=snap.get('dabmux'),
                   offair=[{'id': x['id'], 'label': x['label']} for x in ops.offair_stations(live)],
                   draft=ws().draft_info().get('pending', False))
    return jsonify(out)


def _station_live(sid):
    _need_project()
    u = current_user()
    allowed = allowed_stations(u)
    if allowed is not None and sid not in allowed:
        raise ApiError('You do not have access to this station.', 403)
    s = ws().live().station(sid)
    if not s:
        raise ApiError('Station not found.', 404)
    return s


@bp.get('/api/monitor/<sid>/slide/<path:name>')
@require()
def monitor_slide(sid, name):
    s = _station_live(sid)
    d = (s.get('encoder') or {}).get('slide_dir')
    if not d or '/' in name or name.startswith('.'):
        raise ApiError('Not found.', 404)
    p = Path(d) / name
    if not p.is_file():
        raise ApiError('Not found.', 404)
    return send_file(p, max_age=5)


@bp.get('/api/monitor/<sid>/onair-slide')
@require()
def monitor_onair_slide(sid):
    s = _station_live(sid)
    m = mon()
    if not m or not m.onair:
        raise ApiError('On-air decoding is off.', 404)
    img = m.onair.slide_image(s['subchannel_uid'])
    if not img:
        raise ApiError('No slide decoded yet.', 404)
    data, mime = img
    resp = make_response(data)
    resp.headers['Content-Type'] = mime
    return resp


@bp.get('/api/monitor/<sid>/log')
@require('viewer')
def monitor_log(sid):
    s = _station_live(sid)
    which = request.args.get('which', 'audio')
    name = s['audio_program'] if which == 'audio' else s['pad_program']
    if not name:
        raise ApiError('No such encoder.', 404)
    try:
        text = ws().supervisor().tail(name, 12000)
    except Exception as e:
        raise ApiError(f'Cannot read the log from supervisor: {e}', 502)
    return jsonify(text=mask(text))


@bp.post('/api/monitor/<sid>/restart')
@require('editor')
def monitor_restart(sid):
    s = _station_live(sid)
    which = json_body().get('which', 'audio')
    names = {'audio': [s['audio_program']], 'pad': [s['pad_program']],
             'both': [s['pad_program'], s['audio_program']]}.get(which, [])
    names = [n for n in names if n]
    if not names:
        raise ApiError('No such encoder.', 404)
    try:
        for n in names:
            ws().supervisor().restart(n)
    except Exception as e:
        raise ApiError(f'Restart failed: {e}', 502)
    audit('encoder.restart', ','.join(names))
    return jsonify(ok=True)


# ===================================================================== stations (draft)
@bp.get('/api/stations')
@require('viewer')
def list_stations():
    _need_project()
    p = ws().draft()
    reveal = current_user()['role'] == 'admin' and request.args.get('reveal') == '1'
    return jsonify(stations=[_station_public(s, current_user(), reveal) for s in p.stations()],
                   orphans=p.orphan_services(), cu_used=p.cu_used(), cu_total=TOTAL_CU,
                   draft=ws().draft_info(), offair=ops.offair_stations(p), shared=ops.shared_stations(p))


@bp.post('/api/stations/<sid>/offair')
@require('editor')
def station_offair(sid):
    _edit(lambda p: ops.take_off_air(p, sid, time.strftime('%Y-%m-%d %H:%M')), f'station {sid}: take off air')
    return jsonify(ok=True)


@bp.post('/api/stations/<sid>/share')
@require('editor')
def station_share(sid):
    """Carry another station's audio (regional opt-out off); POST .../onair gives it its own again."""
    host = str(json_body().get('with') or '')
    _edit(lambda p: ops.share_audio(p, sid, host, time.strftime('%Y-%m-%d %H:%M')), f'station {sid}: share {host}\'s audio')
    return jsonify(ok=True)


@bp.delete('/api/stations/<sid>/offair')
@require('editor')
def station_remove_offair(sid):
    """Remove an off-air (or sharing) station for good, and the helper programs chosen with it."""
    helpers = _helpers_to_remove([sid], (json_body() if request.data else {}).get('remove_helpers'))

    def fn(p):
        res = ops.remove_off_air(p, sid)
        if helpers:
            res['fs'] = res['fs'] + ops.remove_programs(p, helpers)['fs']
        return res
    _edit(fn, f'station {sid}: remove (off air)' + (f' with {", ".join(helpers)}' if helpers else ''))
    _unlink_removed([sid], helpers)
    return jsonify(ok=True)


@bp.post('/api/stations/<sid>/onair')
@require('editor')
def station_onair(sid):
    _edit(lambda p: ops.put_on_air(p, sid), f'station {sid}: put on air')
    return jsonify(ok=True)


@bp.get('/api/stations/<sid>')
@require('viewer')
def get_station(sid):
    _need_project()
    shared = next((o for o in ops.shared_stations(ws().draft()) if o['id'] == sid), None)
    p, off = _draft_for(sid)
    s = p.station(sid)
    if not s:
        raise ApiError('Station not found.', 404)
    reveal = current_user()['role'] == 'admin' and request.args.get('reveal') == '1'
    if reveal:
        audit('secret.reveal', sid)
    issues = [i for i in checker.check(p, manager_port=cfg().get('port'))
              if i['ref'].get('station') == sid or i['ref'].get('service') == s['service_uid']
              or i['ref'].get('subchannel') == s['subchannel_uid']
              or i['ref'].get('program') in (s['audio_program'], s['pad_program'])]
    pub = _station_public(s, current_user(), reveal)
    pub['issues'] = [] if off else issues
    tones = current_app.config.get('TONES')
    if pub.get('encoder') and pub['encoder'].get('tone') and tones:
        pub['encoder']['tone_state'] = tones.status(s['encoder']['input'])
    pub['offair'] = off and not shared
    pub['sharing'] = shared
    if off and not shared:
        pub['offair_since'] = next((o['since'] for o in ops.offair_stations(ws().draft()) if o['id'] == sid), None)
    pub['services'] = [{'uid': x.key, 'label': x.get('label'), 'id': x.get('id')} for x in p.services()]
    return jsonify(pub)


@bp.put('/api/stations/<sid>')
@require('editor')
def put_station(sid):
    data = json_body()
    new = data.get('service', {}).get('id') and _norm_sid(data['service']['id']) or sid

    def fn(p):
        links = linkage.read_stations(p).get(sid)
        res = ops.update_station(p, sid, data)
        try:
            linkage.move_station(p, sid, new, links)
        except linkage.LinkError as e:
            raise ApiError(f'Linking: {e}')
        return res
    _station_edit(sid, fn, f'edit station {sid}')
    if new != sid and dyn():
        dyn().rename(sid, new)
    if new != sid and wdog():
        wdog().rename_station(sid, new)
    if new != sid and current_app.config.get('NOWPLAYING'):
        current_app.config['NOWPLAYING'].rename(sid, new)
    return get_station(new)


# ---------------------------------------------------------------- DLS text and slides
SLIDE_EXT = {'.jpg', '.jpeg', '.png'}
_SAFE_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 ._()-]{0,99}$')


def _pad_station(sid, write=False):
    """The station (draft paths, off air too) whose DLS file and slide folder are edited.
    Editors write; so do station users, for their own stations. Viewers only look."""
    _need_project()
    u = current_user()
    if write and not is_editor(u) and u['role'] != 'station':
        raise ApiError('Editor access required.', 403)
    allowed = allowed_stations(u)
    if allowed is not None and sid not in allowed:
        raise ApiError('You do not have access to this station.', 403)
    s = _draft_for(sid)[0].station(sid)
    if not s:
        raise ApiError('Station not found.', 404)
    return s.get('encoder') or {}


def _slide_path(enc, name):
    d = enc.get('slide_dir')
    if not d:
        raise ApiError('This station has no slide folder (set one under DLS & slides).')
    if not _SAFE_NAME.match(name or '') or Path(name).suffix.lower() not in SLIDE_EXT:
        raise ApiError('Slides must be .jpg or .png files with a plain name.')
    return Path(d) / name


def _write_atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('.' + path.name + '.tmp')      # odr-padenc skips it: not an image name
    tmp.write_bytes(data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


@bp.get('/api/stations/<sid>/pad-content')
@require()
def get_pad_content(sid):
    from ..monitor import list_slides, read_dls
    enc = _pad_station(sid)
    dls = (enc.get('dls_files') or [None])[0]
    d = enc.get('slide_dir')
    slides = list_slides(d) if d else None
    return jsonify(dls_file=dls, dls=read_dls(dls) if dls else None, slide_dir=d,
                   slides=[x for x in slides if Path(x['name']).suffix.lower() in SLIDE_EXT] if slides is not None else None)


@bp.put('/api/stations/<sid>/pad-content/dls')
@require()
def put_pad_dls(sid):
    enc = _pad_station(sid, write=True)
    dls = (enc.get('dls_files') or [None])[0]
    if not dls:
        raise ApiError('This station has no DLS file (set one under DLS & slides).')
    text = ' '.join(str(json_body().get('text') or '').split())
    if len(text) > 128:
        raise ApiError('DLS text is at most 128 characters.')
    try:
        _write_atomic(Path(dls), (text + '\n').encode('utf-8'))
    except OSError as e:
        raise ApiError(f'Could not write {dls}: {e.strerror}')
    audit('station.dls', sid, {'text': text})
    return get_pad_content(sid)


@bp.post('/api/stations/<sid>/pad-content/slides')
@require()
def add_pad_slide(sid):
    import base64
    import binascii
    enc = _pad_station(sid, write=True)
    body = json_body()
    path = _slide_path(enc, os.path.basename(str(body.get('name') or '')))
    try:
        data = base64.b64decode(str(body.get('data') or ''), validate=True)
    except (binascii.Error, ValueError):
        raise ApiError('The slide could not be read.')
    if not (data.startswith(b'\xff\xd8\xff') or data.startswith(b'\x89PNG\r\n\x1a\n')):
        raise ApiError('Slides must be JPEG or PNG images.')
    if len(data) > 4 * 1024 * 1024:
        raise ApiError('Slides are at most 4 MB (odr-padenc shrinks them to fit).')
    try:
        _write_atomic(path, data)
    except OSError as e:
        raise ApiError(f'Could not write {path}: {e.strerror}')
    audit('station.slide.add', sid, {'name': path.name})
    return get_pad_content(sid)


@bp.get('/api/stations/<sid>/pad-content/slides/<name>')
@require()
def get_pad_slide(sid, name):
    p = _slide_path(_pad_station(sid), name)
    if not p.is_file():
        raise ApiError('Not found.', 404)
    return send_file(p, max_age=5)


@bp.delete('/api/stations/<sid>/pad-content/slides/<name>')
@require()
def delete_pad_slide(sid, name):
    p = _slide_path(_pad_station(sid, write=True), name)
    try:
        p.unlink()
    except FileNotFoundError:
        raise ApiError('Not found.', 404)
    except OSError as e:
        raise ApiError(f'Could not remove {p}: {e.strerror}')
    audit('station.slide.remove', sid, {'name': name})
    return get_pad_content(sid)


# ---------------------------------------------------------------- simple linking
def _other_mux_labels() -> dict:
    try:
        return json.loads((Path(cfg()['state_dir']) / 'other_muxes.json').read_text())
    except (FileNotFoundError, ValueError, KeyError):
        return {}


@bp.get('/api/linkage')
@require('viewer')
def get_linkage(station=None):
    _need_project()
    # ?station=<SId>: also show that station's linking when it is off air
    station = station or request.args.get('station')
    r = linkage.read(_draft_for(station)[0] if station else ws().draft())
    labels = _other_mux_labels()
    for m in r['muxes']:
        m['label'] = labels.get(m['eid'], '')
    r['channels'] = [c for c, _ in linkage.DAB_CHANNELS]
    return jsonify(r)


@bp.put('/api/linkage/muxes')
@require('editor')
def put_linkage_muxes():
    _need_project()
    muxes = json_body().get('muxes') or []
    if not isinstance(muxes, list) or len(muxes) > 64:
        raise ApiError('Send a list of up to 64 multiplexes.')

    def fn(p):
        try:
            linkage.set_muxes(p, muxes)
        except linkage.LinkError as e:
            raise ApiError(str(e))
        return []
    _edit(fn, 'edit other multiplexes')
    labels = {}
    for m in muxes:
        n = linkage._hx(m.get('eid'))
        if n is not None:
            labels[f'0x{n:04X}'] = str(m.get('label') or '')[:40]
    from ..config import atomic_write
    atomic_write(Path(cfg()['state_dir']) / 'other_muxes.json', json.dumps(labels), mode=0o640)
    return get_linkage()


@bp.post('/api/linkage/adopt')
@require('editor')
def adopt_linkage():
    _need_project()
    out = {}

    def fn(p):
        try:
            out['done'] = linkage.adopt(p)
        except linkage.LinkError as e:
            raise ApiError(str(e))
        return []
    _edit(fn, 'convert linking to the simple editor')
    r = get_linkage().get_json()
    r['converted'] = out.get('done', [])
    return jsonify(r)


@bp.put('/api/stations/<sid>/linkage')
@require('editor')
def put_station_linkage(sid):
    _need_project()
    data = json_body()

    def fn(p):
        try:
            linkage.set_station(p, sid, data)
        except linkage.LinkError as e:
            raise ApiError(str(e))
        return []
    _station_edit(sid, fn, f'station {sid}: linking')
    return get_linkage(sid)


# ---------------------------------------------------------------- dynamic PTY
def dyn():
    return current_app.config.get('DYNPTY')


# ---------------------------------------------------------------- announcements, live
def _clusters(p) -> list:
    ens = p.sec('ensemble')
    an = ens.child('announcements') if ens is not None else None
    return list(an.children) if an is not None and an.children else []


def _live_rc():
    from ..livectl import RemoteControl
    live = ws().live()
    rc = RemoteControl.from_project(live, cfg())
    if rc is None:
        raise ApiError('The running mux has no remote control: add a remotecontrol section to switch announcements.')
    return live, rc


@bp.get('/api/announcements/live')
@require('viewer')
def announcements_live():
    """Which clusters of the running mux are switched on now."""
    from ..livectl import RCError
    _need_project()
    live, rc = _live_rc()
    out = []
    for c in _clusters(live):
        row = {'name': c.key, 'cluster': c.get('cluster'), 'subchannel': c.get('subchannel'),
               'flags': [k.key for k in (c.child('flags').children if c.child('flags') is not None and c.child('flags').children else [])
                         if str(k.value).lower() in ('true', '1', 'yes')]}
        try:
            row['active'] = rc.get(c.key, 'active').strip() in ('1', 'true')
            row['stop_in'] = rc.get(c.key, 'stop_in').strip()
        except RCError as e:
            row['error'] = str(e)
        out.append(row)
    return jsonify(clusters=out)


@bp.post('/api/announcements/<name>')
@require('editor')
def announcement_switch(name):
    """Start or stop an announcement cluster now (optionally stopping by itself after `minutes`)."""
    from ..livectl import RCError
    _need_project()
    live, rc = _live_rc()
    if name not in [c.key for c in _clusters(live)]:
        raise ApiError('This cluster is not in the running mux (Apply it first).', 404)
    data = json_body()
    on = bool(data.get('active'))
    minutes = parse_int(data.get('minutes'))
    if minutes is not None and not 1 <= minutes <= 240:
        raise ApiError('Minutes must be 1..240.')
    try:
        cmds = [(name, 'active', 1 if on else 0)]
        if on and minutes:
            cmds.append((name, 'stop_in', minutes * 60000))
        rc.set_many(cmds)
    except RCError as e:
        raise ApiError(str(e))
    audit('announcement', name, {'active': on, 'minutes': minutes})
    return announcements_live()


@bp.get('/api/stations/<sid>/dynpty')
@require('viewer')
def get_dynpty(sid):
    from ..dynpty import PTY_NAMES
    d = dyn()
    conf = d.get(sid) if d else None
    return jsonify(config=conf or {'enabled': False, 'url': '', 'path': '', 'rules': [], 'numbers': False,
                                    'default': 'config', 'interval': 30},
                   status=(d.status.get(sid) if d else None), names=PTY_NAMES)


@bp.put('/api/stations/<sid>/dynpty')
@require('editor')
def put_dynpty(sid):
    from ..dynpty import DynPtyError, validate
    if not dyn():
        raise ApiError('Dynamic PTY is not available.')
    if ws().live().station(sid) is None and _draft_for(sid)[0].station(sid) is None:
        raise ApiError('Station not found.', 404)
    try:
        conf = validate(json_body())
    except DynPtyError as e:
        raise ApiError(str(e))
    dyn().put(sid, conf)
    audit('station.dynpty', sid, {'enabled': conf['enabled'], 'url': conf['url']})
    return get_dynpty(sid)


@bp.post('/api/stations/<sid>/dynpty/test')
@require('editor')
def test_dynpty(sid):
    from ..dynpty import DynPtyError, PTY_NAMES, evaluate, validate
    try:
        conf = validate({**json_body(), 'enabled': True})
        r = evaluate(conf)
    except DynPtyError as e:
        return jsonify(ok=False, error=str(e))
    pty = r['pty']
    if pty == 'config':
        st = ws().live().station(sid)
        svc = st and st.get('service') or {}
        pty = parse_int(svc.get('pty'), 0)
    from ..dynpty import announce_matches
    ann = conf.get('announce')
    return jsonify(ok=True, value=r['value'], why=r['why'], pty=pty,
                   name=PTY_NAMES[pty] if isinstance(pty, int) else None,
                   announce={'cluster': ann['cluster'], 'matched': announce_matches(r['value'], ann['match'])} if ann else None)


# ===================================================================== scheduler
def sched():
    return current_app.config.get('SCHEDULER')


def _sched_public(ev: dict) -> dict:
    ev = dict(ev)
    ev['actions'] = [{**a, 'input': mask(a['input'])} if a.get('input') else a for a in ev.get('actions', [])]
    return ev


def _sched_body(old: dict | None) -> dict:
    body = json_body()
    olds = [a for a in (old or {}).get('actions', []) if a.get('input')]
    for a in body.get('actions') or []:
        if a.get('input'):
            prev = next((o['input'] for o in olds if o['station'] == a.get('station')), None)
            a['input'] = unmask(a['input'], prev) if prev else a['input']
    return body


@bp.get('/api/schedule')
@require('viewer')
def get_schedule():
    from ..dynpty import PTY_NAMES
    if not sched():
        raise ApiError('The scheduler is not available.')
    out = sched().overview()
    out['events'] = [_sched_public(e) for e in out['events']]
    stations = []
    if ws().configured:
        p = ws().live()
        stations = [{'id': s['id'], 'label': s['label'], 'shortlabel': s.get('shortlabel'), 'bitrate': s['bitrate'],
                     'pty': parse_int((s['service'] or {}).get('pty'), 0), 'local': s['feed'] == 'local',
                     'input': mask((s.get('encoder') or {}).get('input') or ''), 'offair': False}
                    for s in p.stations() if s['kind'] != 'data']
        stations += [{'id': o['id'], 'label': o['label'], 'bitrate': o['bitrate'], 'offair': True}
                     for o in ops.offair_stations(p)]
        stations += [{'id': o['id'], 'label': o['label'], 'bitrate': o['bitrate'], 'offair': False, 'shared': True,
                      'with': o['with']} for o in ops.shared_stations(p)]
        out['cu_used'], out['cu_total'] = p.cu_used(), TOTAL_CU
    out['stations'] = stations
    out['pty_names'] = PTY_NAMES
    out['dynpty'] = sorted(k for k, c in (dyn().configs() if dyn() else {}).items() if c.get('enabled'))
    return jsonify(out)


@bp.post('/api/schedule')
@require('editor')
def create_schedule():
    from ..scheduler import ScheduleError
    try:
        ev = sched().create(_sched_body(None), current_user()['username'])
    except ScheduleError as e:
        raise ApiError(str(e))
    audit('schedule.create', ev['name'])
    return jsonify(ok=True, id=ev['id'])


@bp.put('/api/schedule/<eid>')
@require('editor')
def update_schedule(eid):
    from ..scheduler import ScheduleError
    try:
        ev = sched().update(eid, _sched_body(sched().event(eid)))
    except ScheduleError as e:
        raise ApiError(str(e))
    audit('schedule.update', ev['name'])
    return jsonify(ok=True)


@bp.delete('/api/schedule/<eid>')
@require('editor')
def delete_schedule(eid):
    ev = sched().event(eid)
    if not ev:
        raise ApiError('No such event.', 404)
    res = sched().delete(eid, current_user()['username'])
    if not res.get('written', res.get('ok')):
        raise ApiError(f'Could not put back what the event changed, so it was kept: {res.get("message")}')
    audit('schedule.delete', ev['name'])
    return jsonify(ok=True)


@bp.post('/api/schedule/<eid>/<action>')
@require('editor')
def run_schedule(eid, action):
    from ..scheduler import ScheduleError
    ev = sched().event(eid)
    if not ev or action not in ('start', 'end'):
        raise ApiError('No such event.', 404)
    try:
        res = (sched().start_now(eid, current_user()['username']) if action == 'start'
               else sched().end_now(eid, current_user()['username']))
    except ScheduleError as e:
        raise ApiError(str(e))
    audit(f'schedule.{action}', ev['name'], {'ok': res.get('ok'), 'message': res.get('message')})
    if mon():
        mon()._project_cache = (0, None)
    return jsonify(ok=bool(res.get('ok')), message=res.get('message', ''), live=bool(res.get('live')),
                   log=res.get('log', []))


def _norm_sid(v):
    n = parse_int(v)
    if n is None:
        return v
    return f'{n:04X}' if n <= 0xFFFF else f'{n:08X}'


@bp.post('/api/stations')
@require('editor')
def add_station():
    data = json_body()
    res = _edit(lambda p: ops.add_station(p, data), f'add station {data.get("label")}')
    return jsonify(ok=True, station=res['station'])


@bp.post('/api/stations/<sid>/feed')
@require('editor')
def set_feed(sid):
    data = json_body()
    feed = data.get('feed')
    _station_edit(sid, lambda p: ops.set_feed(p, sid, feed, data.get('opts') or {}), f'station {sid}: feed → {feed}')
    return jsonify(ok=True)


@bp.post('/api/stations/plan')
@require('editor')
def stations_plan():
    _need_project()
    data = json_body()
    try:
        pl = renumber.plan(ws().draft(), data.get('order') or [], data.get('remove') or [], data.get('mode', 'keep'))
    except renumber.RenumberError as e:
        raise ApiError(str(e))
    return jsonify(pl)


@bp.post('/api/stations/reorder')
@require('editor')
def stations_reorder():
    data = json_body()
    rm = data.get('remove') or []
    helpers = _helpers_to_remove(rm, data.get('remove_helpers'))

    def fn(p):
        res = renumber.apply(p, data.get('order') or [], rm, data.get('mode', 'keep'))
        if helpers:
            res['fs'] = list(res.get('fs') or []) + ops.remove_programs(p, helpers)['fs']
        return res
    res = _edit(fn, ('remove ' + ', '.join(rm + helpers) + ' and ' if rm else '') + f'reorder ({data.get("mode", "renumber")})')
    _unlink_removed(rm, helpers)
    return jsonify(ok=True, plan=res)


def _helpers_to_remove(stations, names) -> list:
    """The helper programs of `stations` the user chose to delete along with them."""
    if not names or not wdog():
        return []
    mine = set()
    for s in stations:
        mine.update(wdog().helpers_of(s))
    return [n for n in names if isinstance(n, str) and n in mine]


def _unlink_removed(stations, deleted):
    """After stations are removed: forget their deleted helpers, and detach the ones kept."""
    if not wdog():
        return
    wdog().forget(deleted)
    for s in stations:
        for n in wdog().helpers_of(s):
            h = wdog().helpers().get(n) or {}
            wdog().set_helper(n, None, bool(h.get('watch')))


@bp.post('/api/stations/<sid>/components')
@require('editor')
def add_component(sid):
    """Add a secondary component: this station's subchannel shown under another service."""
    data = json_body()

    def fn(p):
        s = p.station(sid)
        if not s:
            raise ops.OpError('Station not found.')
        svc = data.get('service')
        if not p.service(svc):
            raise ops.OpError('Unknown service.')
        uid = s['component_uid'] + '-sub' if s['component_uid'] else ops.next_uid([c.key for c in p.components()], 'comp-')
        n = 2
        base = uid
        while p.component(uid):
            uid = f'{base}{n}'
            n += 1
        from ..infofile import Node
        c = Node(uid, None, [])
        lab = Node('label', data.get('label') or s['label'])
        lab.quoted = True
        c.append(lab)
        sl = Node('shortlabel', data.get('shortlabel') or (data.get('label') or s['label'])[:8])
        sl.quoted = True
        c.append(sl)
        c.append(Node('service', svc))
        c.append(Node('subchannel', s['subchannel_uid']))
        ops.set_user_apps(c, data.get('user_apps') or ['slideshow'])
        comps = p.sec('components', create=True)
        prim = p.component(s['component_uid']) if s['component_uid'] else None
        comps.append(c, comps.children.index(prim) + 1 if prim is not None else None)
        return []
    _station_edit(sid, fn, f'add secondary component to {sid}')
    return jsonify(ok=True)


@bp.put('/api/components/<uid>')
@require('editor')
def put_component(uid):
    data = json_body()

    def fn(p):
        c = p.component(uid)
        if c is None:
            raise ops.OpError('Component not found.')
        ops.update_fields(c, data, ['label', 'shortlabel', 'service', 'type', 'figtype', 'address', 'datagroup'])
        if 'user_apps' in data:
            ops.set_user_apps(c, data['user_apps'])
        return []
    _station_edit(None, fn, f'edit component {uid}', component=uid)
    return jsonify(ok=True)


@bp.delete('/api/components/<uid>')
@require('editor')
def delete_component(uid):
    def fn(p):
        comps = p.sec('components')
        if comps is None or comps.child(uid) is None:
            raise ops.OpError('Component not found.')
        comps.remove(uid)
        return []
    _station_edit(None, fn, f'remove component {uid}', component=uid)
    return jsonify(ok=True)


# ===================================================================== ensemble & sections
@bp.get('/api/ensemble')
@require('viewer')
def get_ensemble():
    _need_project()
    p = ws().draft()
    return jsonify(p.ensemble())


@bp.put('/api/ensemble')
@require('editor')
def put_ensemble():
    data = json_body()
    _edit(lambda p: ops.set_ensemble(p, data), 'edit ensemble')
    return get_ensemble()


def _section_node(p, name, create=False):
    if name == 'ensemble.announcements':
        ens = p.sec('ensemble', create=create)
        return ens.block('announcements', create=create) if ens is not None else None
    return p.sec(name, create=create)


@bp.get('/api/section/<name>')
@require('viewer')
def get_section(name):
    _need_project()
    if name not in SECTIONS:
        raise ApiError('Unknown section.', 404)
    n = _section_node(ws().draft(), name)
    return jsonify(n.to_dict() if n is not None and n.children is not None else {})


@bp.put('/api/section/<name>')
@require('editor')
def put_section(name):
    if name not in SECTIONS:
        raise ApiError('Unknown section.', 404)
    data = json_body()

    def fn(p):
        n = _section_node(p, name, create=True)
        merge_json(n, data)
        if not n.children:
            parent = n.parent
            if parent is not None:
                parent.remove(n)
        return []
    _edit(fn, f'edit {name}')
    return get_section(name)


# ===================================================================== data services
@bp.post('/api/data-services')
@require('editor')
def add_data_service():
    data = json_body()
    from ..dataservices import add_data_service as add, set_attached

    def fn(p):
        r = add(p, data)
        if data.get('attached'):
            set_attached(p, r['station'], data['attached'])
        return r
    res = _edit(fn, f'add data service {data.get("label")}')
    return jsonify(ok=True, station=res['station'])


@bp.put('/api/data-services/<sid>')
@require('editor')
def put_data_service(sid):
    data = json_body()
    from ..dataservices import update_data_service as upd, set_attached

    def fn(p):
        # attachments first: the update may change the service id, and with it the key `sid`
        if 'attached' in data:
            set_attached(p, sid, data.get('attached') or [])
        upd(p, sid, data)
        return []
    _edit(fn, f'edit data service {sid}')
    return jsonify(ok=True)


@bp.get('/api/data-services/<sid>/inspect')
@require('viewer')
def inspect_dat(sid):
    _need_project()
    from ..datfile import inspect
    st = ws().draft().station(sid)
    if not st or st['kind'] != 'data':
        raise ApiError('Data service not found.', 404)
    path = (st['subchannel'] or {}).get('inputuri') or ''
    addr = (st['component'] or {}).get('address')
    out = inspect(path, addr)
    if out.get('ok') or out.get('addresses'):
        # SPI: check that the logos/EPG are tied to services the mux really broadcasts (ECC + EId + SId)
        from ..datfile import spi_services, spi_vs_mux
        p = ws().draft()
        try:
            with open(path, 'rb') as f:
                data = f.read(4 * 1024 * 1024)
            a = parse_int(addr) if addr is not None else None
            spi = spi_services(data, a)
        except (OSError, ValueError):
            spi = None
        if spi:
            ens = p.ensemble()
            svcs = [{'label': x.get('label'), 'sid': parse_int(x.get('id')), 'ecc': parse_int(x.get('ecc'))} for x in p.services()]
            rows, problems = spi_vs_mux(spi, {'ecc': parse_int(ens.get('ecc')), 'id': parse_int(ens.get('id'))}, svcs)
            out['spi'] = {'services': rows,
                          'ensemble': f'{spi["ensemble"]["ecc"]:02X}.{spi["ensemble"]["eid"]:04X}' if spi.get('ensemble') else None}
            out['problems'] = out.get('problems', []) + problems
            out['ok'] = not out['problems']
    return jsonify(out)


@bp.get('/api/data-services/<sid>/attached')
@require('viewer')
def get_attached(sid):
    _need_project()
    from ..dataservices import attached_services
    try:
        attached = [] if sid == '-' else attached_services(ws().draft(), sid)    # '-': a new one
    except ops.OpError as e:
        raise ApiError(str(e), 404)
    f = _rc_features()
    # True: the running odr-dabmux shares one component between stations; False: it can't
    # (copies would stay empty on receivers); None: the mux can't be asked right now
    return jsonify(attached=attached, shared=bool(f.get('shared_components')) if f.get('reachable') else None)


@bp.delete('/api/stations/<sid>')
@require('editor')
def delete_station(sid):
    """Remove a single station *without* renumbering others (data services, DMB)."""
    helpers = _helpers_to_remove([sid], (json_body() if request.data else {}).get('remove_helpers'))

    def fn(p):
        s = p.station(sid)
        if not s:
            raise ops.OpError('Station not found.')
        fs = []
        renumber._remove_station(p, s, fs, time.strftime('%Y%m%d-%H%M%S'))
        if helpers:
            fs += ops.remove_programs(p, helpers)['fs']
        return fs
    _station_edit(sid, fn, f'remove {sid}')
    _unlink_removed([sid], helpers)
    return jsonify(ok=True)


# ===================================================================== checks
@bp.get('/api/checks')
@require('viewer')
def get_checks():
    _need_project()
    return jsonify(issues=checker.check(ws().draft(), check_fs=cfg().get('check_fs', True), manager_port=cfg().get('port')))


@bp.post('/api/checks/dabmux')
@require('editor')
def check_dabmux():
    _need_project()
    from ..validate import check_with_dabmux
    dm = (capabilities.detect(cfg()).get('tools') or {}).get('odr-dabmux')
    return jsonify(check_with_dabmux(ws().draft().texts()['mux'], dm))


@bp.post('/api/checks/fix')
@require('editor')
def fix_checks():
    fix = json_body().get('fix')
    if fix not in ('repair-labels', 'fix-log-names', 'drop-empty', 'fix-subch-ids', 'sync-encoder-bitrate', 'escape-percent'):
        raise ApiError('Unknown fix.')
    changed = []

    def fn(p):
        changed.extend(checker.apply_fix(p, fix))
        return []
    _edit(fn, f'fix: {fix}')
    return jsonify(ok=True, changed=changed)


# ===================================================================== draft / apply / backups
@bp.get('/api/draft')
@require('viewer')
def get_draft():
    _need_project()
    info = ws().draft_info()
    info['diff'] = ws().diff() if info['pending'] else []
    if info['pending']:
        try:
            plan = ws().live_plan()
            info['plan'] = {k: plan.get(k) for k in ('mux_changed', 'live', 'mode', 'changes', 'why', 'moves')}
            info['plan']['sup_changed'] = ws().live().texts()['sups'] != ws().draft().texts()['sups']
            info['plan']['reload'] = cfg().get('supervisor_reload') or 'update'
        except Exception as e:  # never let the preview break the page
            info['plan'] = {'mux_changed': True, 'live': False, 'changes': [], 'why': str(e)}
    return jsonify(info)


@bp.post('/api/draft/discard')
@require('editor')
def discard_draft():
    ws().discard()
    audit('draft.discard')
    return jsonify(ok=True)


@bp.get('/api/apply/progress')
@require('viewer')
def apply_progress():
    pr = dict(ws().progress)
    pr['now'] = time.time()
    return jsonify(pr)


@bp.post('/api/apply')
@require('editor')
def apply():
    _need_project()
    if ws().progress.get('running'):
        raise ApiError('An Apply or rollback is already running.', 409)
    ws().begin('apply')
    try:
        return _apply()
    finally:
        ws().end()


def _apply():
    ws().step('Checking the config')
    p = ws().draft()
    body = json_body()
    dabmux_note = None
    errors = [i for i in checker.check(p, manager_port=cfg().get('port')) if i['severity'] == 'error']
    if errors and not body.get('force'):
        return jsonify(ok=False, blocked=True, errors=errors,
                       message=f'{len(errors)} error(s) would stop odr-dabmux or an encoder. Fix them or apply anyway.'), 409
    # let odr-dabmux itself parse the new config first; a config it rejects is never written
    if cfg().get('validate_with_dabmux', True) and ws().live().texts()['mux'] != p.texts()['mux']:
        from ..validate import check_with_dabmux
        dm = (capabilities.detect(cfg()).get('tools') or {}).get('odr-dabmux')
        ws().step('Test-running odr-dabmux on the new config')
        v = check_with_dabmux(p.texts()['mux'], dm)
        if v.get('skipped'):
            dabmux_note = v['message']
        if not v['ok'] and not body.get('force_dabmux'):
            audit('apply.rejected_by_dabmux', v['message'])
            return jsonify(ok=False, blocked=True, dabmux=True, message=f'odr-dabmux rejected the new config: {v["message"]}',
                           errors=[{'severity': 'error', 'code': 'dabmux', 'message': v['message'], 'ref': {}}],
                           log=v.get('log', '')), 409
    res = ws().apply(current_user()['username'], how=str(body.get('how') or 'auto'))
    if dabmux_note:
        res.setdefault('log', []).insert(0, 'note: ' + dabmux_note)
        res['warning'] = dabmux_note
    db.x('INSERT INTO applies(ts, username, backup, status, message, log) VALUES (?,?,?,?,?,?)',
         (time.time(), current_user()['username'], res.get('backup', ''), 'ok' if res['ok'] else 'error',
          res.get('message', ''), __import__('json').dumps(res.get('log', []))))
    audit('apply', res.get('backup', ''), {'ok': res['ok'], 'message': res.get('message')})
    if mon():
        mon()._project_cache = (0, None)
    return jsonify(res), (200 if res['ok'] else 500)


@bp.get('/api/backups')
@require('viewer')
def list_backups():
    _need_project()
    return jsonify(backups=ws().backups()[:100],
                   applies=db.q('SELECT * FROM applies ORDER BY id DESC LIMIT 50'))


@bp.get('/api/backups/<bid>/diff')
@require('viewer')
def backup_diff(bid):
    import difflib
    import json as _json
    bdir = Path(ws().backup_dir) / bid
    if '/' in bid or not (bdir / 'manifest.json').exists():
        raise ApiError('Not found.', 404)
    man = _json.loads((bdir / 'manifest.json').read_text())
    out = []
    for path, info in man['files'].items():
        old = (bdir / info['backup']).read_text(errors='surrogateescape') if info.get('backup') else ''
        try:
            cur = Path(path).read_text(errors='surrogateescape')
        except OSError:
            cur = ''
        if old != cur:
            out.append({'path': path, 'diff': mask(''.join(difflib.unified_diff(
                cur.splitlines(True), old.splitlines(True), f'{path} (now)', f'{path} (backup {bid})')))})
    return jsonify(files=out, fs=man.get('fs', []))


@bp.post('/api/backups/<bid>/rollback')
@require('editor')
def rollback(bid):
    if ws().progress.get('running'):
        raise ApiError('An Apply or rollback is already running.', 409)
    ws().begin('rollback')
    try:
        res = ws().rollback(bid, current_user()['username'])
    except FileNotFoundError:
        raise ApiError('Backup not found.', 404)
    finally:
        ws().end()
    audit('rollback', bid, {'ok': res['ok']})
    return jsonify(res), (200 if res['ok'] else 500)


# ===================================================================== whole-setup backup
def _np():
    return current_app.config.get('NOWPLAYING')


RESTORE_MAX = 64 * 1024 * 1024
RESTORE_PARTS = ('config', 'dynpty', 'schedule', 'settings', 'users', 'pad', 'nowplaying', 'watchdog')


def _upload_path():
    return Path(cfg()['state_dir']) / 'restore-upload.zip'


def _user_rows_export():
    rows = []
    for u in db.q('SELECT * FROM users ORDER BY username'):
        rows.append({k: u[k] for k in ('username', 'display_name', 'pw_hash', 'role', 'disabled', 'must_change_pw')}
                    | {'stations': [r['station'] for r in db.q('SELECT station FROM user_stations WHERE user_id = ?',
                                                               (u['id'],))]})
    return rows


@bp.get('/api/setup-backup')
@require('admin')
def setup_backup_export():
    """Download the whole setup as one .zip."""
    from .. import backup
    _need_project()
    flag = lambda k: request.args.get(k) in ('1', 'true', 'yes')
    sch = sched()
    data = backup.export(ws(), cfg(), SETTING_KEYS, keys=flag('keys'), users=flag('users'), pad=flag('pad'),
                         dynpty=dyn().configs() if dyn() else None,
                         schedule=sch.load() if sch else None,
                         user_rows=_user_rows_export() if flag('users') else None,
                         nowplaying=_np().configs() if _np() else None, nowplaying_dir=_np().dir if _np() else None,
                         watchdog=wdog().load() if wdog() else None)
    label = re.sub(r'[^A-Za-z0-9_-]+', '-', ws().live().ensemble().get('label') or 'mux').strip('-') or 'mux'
    name = f'odr-mux-manager-{label}-{time.strftime("%Y%m%d-%H%M")}.zip'
    audit('setup.export', name, {k: flag(k) for k in ('keys', 'users', 'pad')})
    resp = make_response(data)
    resp.headers['Content-Type'] = 'application/zip'
    resp.headers['Content-Disposition'] = f'attachment; filename="{name}"'
    resp.headers['Cache-Control'] = 'no-store'
    return resp


def _restore_summary(arc):
    from .. import backup
    out = arc.summary()
    out['configured'] = ws().configured
    if ws().configured:
        live = ws().live()
        cur = {'mux_path': str(cfg()['mux_path']), 'sups': list(live.texts()['sups'])}
        plan = backup.plan_files(arc, cfg()['project_root'], cur)
        out['target'] = {'root': cfg()['project_root'], 'mux': plan['mux'],
                         'sups': [{'rel': k, 'path': v} for k, v in plan['sups'].items()]}
    return out


@bp.post('/api/setup-backup/inspect')
@require('admin')
def setup_backup_inspect():
    """Upload a backup .zip (raw body) and see what is in it."""
    from .. import backup
    try:
        request.max_content_length = RESTORE_MAX
    except (AttributeError, TypeError):
        pass
    data = request.get_data(cache=False)
    if not data:
        raise ApiError('No file received.')
    try:
        arc = backup.Archive(data)
        out = _restore_summary(arc)
    except backup.BackupError as e:
        raise ApiError(str(e))
    p = _upload_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(p) + '.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(data)
    os.replace(str(p) + '.tmp', p)
    return jsonify(out)


@bp.post('/api/setup-backup/restore')
@require('admin')
def setup_backup_restore():
    """Restore the uploaded backup. With a mux here, the config goes into the draft (review, Apply);
    on a new server, the files are written into the empty folder `root` and imported."""
    from .. import backup
    data = json_body()
    parts = {k: bool((data.get('parts') or {}).get(k)) for k in RESTORE_PARTS}
    if not any(parts.values()):
        raise ApiError('Pick something to restore.')
    try:
        arc = backup.Archive(_upload_path().read_bytes())
    except FileNotFoundError:
        raise ApiError('Upload the backup file again.', 409)
    except backup.BackupError as e:
        raise ApiError(str(e))
    log, notes = [], []
    c = cfg()
    try:
        if parts['config'] or parts['pad']:
            if ws().configured:
                root = c['project_root']
            else:
                root = os.path.realpath(_str(data, 'root', 1024, True, 'Folder'))
                if not os.path.isdir(root):
                    raise ApiError('Folder not found.', 404)
                if not parts['config']:
                    raise ApiError('On a new server, restore the mux config too.')
        if parts['config']:
            if ws().configured:
                if ws().progress.get('running'):
                    raise ApiError('An Apply is running: try again when it is done.', 409)
                live = ws().live()
                lt = live.texts()
                cur = {'mux_path': str(c['mux_path']), 'sups': list(lt['sups']), 'texts': lt}
                texts, plan, n = backup.restore_texts(arc, root, cur)
                notes += n
                try:
                    changed = ws().replace_draft(texts, current_user()['username'], 'restored a setup backup')
                except Exception as e:
                    raise ApiError(f'The backup could not be read: {e}')
                log.append('the backup is in the draft: review it under Draft and Apply' if changed
                           else 'the config in the backup is the same as the live one')
            else:
                texts, plan, n = backup.restore_texts(arc, root, None)
                notes += n
                log += backup.write_new(texts, plan)
                sups = list(texts['sups'])
                Project.load(root, plan['mux'], sups)
                c.update(project_root=root, mux_path=plan['mux'], supervisor_paths=sups)
                cfgmod.save(c)
                if mon():
                    mon()._project_cache = (0, None)
                log.append('imported the restored mux: Apply is not needed, but start the encoders and '
                           'odr-dabmux (or reload supervisor) to put it on air')
                if sups:
                    notes.append('supervisord must load ' + ', '.join(sups) + ' (an [include] in its config) '
                                 'for the encoders to run')
        if parts['pad']:
            log += backup.restore_pad(arc, root)
        if parts['nowplaying'] and _np():
            log += backup.restore_nowplaying(arc, _np())
        if parts['watchdog'] and wdog():
            log += backup.restore_watchdog(arc, wdog())
        if parts['dynpty'] and dyn():
            conf = arc.json('state/dynpty.json') or {}
            dp = dyn()
            for k in list(dp.configs()):
                if k not in conf:
                    dp.put(k, None)
            for k, v in conf.items():
                if isinstance(v, dict):
                    dp.put(str(k), v)
            log.append(f'dynamic PTY rules restored ({len(conf)})')
        if parts['schedule'] and sched():
            ev = (arc.json('state/schedule.json') or {}).get('events') or []
            s = sched()
            with s.lock:
                d = s.load()
                d['events'] = [e for e in ev if isinstance(e, dict)]
                s.save(d)
            log.append(f'schedule restored ({len(ev)} events)')
        if parts['settings']:
            st = arc.json('state/settings.json') or {}
            for k, typ in SETTING_KEYS.items():
                if k in st and (st[k] is None or isinstance(st[k], typ) or (typ is float and isinstance(st[k], int))):
                    c[k] = st[k]
            cfgmod.save(c)
            capabilities.invalidate()
            log.append('settings restored')
        if parts['users']:
            added, skipped = [], []
            for u in arc.json('state/users.json') or []:
                if not isinstance(u, dict) or not USERNAME_RE.match(str(u.get('username', ''))) \
                        or u.get('role') not in ROLES or not str(u.get('pw_hash') or ''):
                    continue
                if db.q1('SELECT id FROM users WHERE username = ?', (u['username'],)):
                    skipped.append(u['username'])
                    continue
                uid = db.x('INSERT INTO users(username, display_name, pw_hash, role, disabled, must_change_pw, created_at) '
                           'VALUES (?,?,?,?,?,?,?)', (u['username'], str(u.get('display_name') or '')[:64], u['pw_hash'],
                                                      u['role'], int(bool(u.get('disabled'))),
                                                      int(bool(u.get('must_change_pw'))), time.time()))
                for st_ in u.get('stations') or []:
                    db.x('INSERT OR IGNORE INTO user_stations(user_id, station) VALUES (?,?)', (uid, str(st_)[:16]))
                added.append(u['username'])
            log.append(f'users added: {", ".join(added) or "none"}')
            if skipped:
                notes.append(f'users already here were left as they are: {", ".join(skipped)}')
    except backup.BackupError as e:
        raise ApiError(str(e))
    except OSError as e:
        raise ApiError(f'Could not write: {e}')
    _upload_path().unlink(missing_ok=True)
    audit('setup.restore', arc.man.get('ensemble') or '', {'parts': [k for k, v in parts.items() if v]})
    return jsonify(ok=True, log=log, notes=notes, draft=ws().draft_info() if ws().configured else None)


@bp.get('/api/raw')
@require('viewer')
def raw_files():
    _need_project()
    which = request.args.get('which', 'draft')
    p = ws().draft() if which == 'draft' else ws().live()
    t = p.texts()
    reveal = current_user()['role'] == 'admin' and request.args.get('reveal') == '1'
    m = (lambda x: x) if reveal else mask
    return jsonify(mux={'path': str(p.mux_path), 'text': m(t['mux'])},
                   supervisor=[{'path': k, 'text': m(v)} for k, v in t['sups'].items()])


# ===================================================================== capabilities / reference
@bp.get('/api/capabilities')
@require('viewer')
def caps():
    c = capabilities.detect(cfg(), max_age=0 if request.args.get('refresh') else 300)
    return jsonify(c)


@bp.get('/api/reference')
@require()
def reference():
    return jsonify(uep=[{'bitrate': r, 'level': l, 'cu': c} for (r, l), c in sorted(UEP_TABLE.items())],
                   mp2_48k=MP2_BITRATES_48K, mp2_24k=MP2_BITRATES_24K, total_cu=TOTAL_CU,
                   announcements=ops.ANNOUNCEMENT_TYPES)


# ===================================================================== import
@bp.get('/api/fs')
@require('admin')
def fs_list():
    path = request.args.get('path') or '/'
    if not os.path.isabs(path) or '\x00' in path:
        raise ApiError('Path must be absolute.')
    path = os.path.realpath(path)
    if not os.path.isdir(path):
        raise ApiError('Not a directory.', 404)
    exts = tuple('.' + e.strip().lower() for e in (request.args.get('files', '')).split(',') if e.strip())
    entries = []
    try:
        with os.scandir(path) as it:
            for e in it:
                if e.name.startswith('.') and request.args.get('hidden') != '1':
                    continue
                try:
                    st = e.stat(follow_symlinks=True)
                except OSError:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    entries.append({'name': e.name, 'dir': True})
                elif exts and stat.S_ISREG(st.st_mode) and e.name.lower().endswith(exts):
                    entries.append({'name': e.name, 'dir': False, 'size': st.st_size, 'mtime': st.st_mtime})
                if len(entries) >= 2000:
                    break
    except PermissionError:
        raise ApiError('Permission denied for the service user.', 403)
    entries.sort(key=lambda x: (not x['dir'], x['name'].lower()))
    return jsonify(path=path, parent=os.path.dirname(path) if path != '/' else None,
                   writable=os.access(path, os.W_OK), entries=entries)


@bp.post('/api/import/scan')
@require('admin')
def import_scan():
    data = json_body()
    root = os.path.realpath(_str(data, 'root', 1024, True, 'Folder'))
    if not os.path.isdir(root):
        raise ApiError('Folder not found.', 404)
    muxes = [str(p) for p in find_mux_files(Path(root))]
    sups = [str(p) for p in find_supervisor_files(Path(root))]
    mux = data.get('mux_path') or next((m for m in muxes if m.endswith('/conf.mux')), muxes[0] if muxes else None)
    preview = None
    if mux:
        try:
            p = Project.load(root, mux, data.get('supervisor_paths') if data.get('supervisor_paths') is not None else sups)
            sts = p.stations()
            preview = {'ensemble': p.ensemble().get('label'), 'stations': len(sts),
                       'local': sum(1 for s in sts if s['feed'] == 'local'),
                       'external': sum(1 for s in sts if s['feed'] == 'external'),
                       'data': sum(1 for s in sts if s['kind'] != 'audio'),
                       'programs': len(p.programs()), 'cu': p.cu_used(),
                       'list': [{'label': s['label'], 'feed': s['feed'], 'codec': s['codec'], 'bitrate': s['bitrate'],
                                 'ptag': s['ptag'], 'audio_program': s['audio_program']} for s in sts],
                       'issues': checker.check(p)[:40]}
        except Exception as e:
            preview = {'error': f'Could not read the files: {e}'}
    others = sorted(set(str(p) for p in Path(root).glob('*.conf')) | set(str(p) for p in Path(root).glob('**/*.conf')
                                                                        if 'supervisor' in str(p)))[:50]
    return jsonify(root=root, mux_files=muxes, supervisor_files=sups, other_conf=others, mux_path=mux, preview=preview)


@bp.post('/api/import')
@require('admin')
def do_import():
    data = json_body()
    root = os.path.realpath(_str(data, 'root', 1024, True, 'Folder'))
    mux = os.path.realpath(_str(data, 'mux_path', 1024, True, 'Mux file'))
    sups = [os.path.realpath(s) for s in (data.get('supervisor_paths') or []) if isinstance(s, str)]
    if not os.path.isfile(mux):
        raise ApiError('Mux file not found.')
    for s in sups:
        if not os.path.isfile(s):
            raise ApiError(f'{s} not found.')
    try:
        Project.load(root, mux, sups)
    except Exception as e:
        raise ApiError(f'Could not read the files: {e}')
    if ws().has_draft():
        ws().discard()
    c = cfg()
    c.update(project_root=root, mux_path=mux, supervisor_paths=sups)
    cfgmod.save(c)
    if mon():
        mon()._project_cache = (0, None)
    audit('import', root, {'mux': mux, 'supervisor': sups})
    return jsonify(ok=True)


# ===================================================================== users
def _user_row(u):
    st = [r['station'] for r in db.q('SELECT station FROM user_stations WHERE user_id = ?', (u['id'],))]
    return {'id': u['id'], 'username': u['username'], 'display_name': u['display_name'], 'role': u['role'],
            'disabled': bool(u['disabled']), 'must_change_pw': bool(u['must_change_pw']), 'stations': st,
            'last_login': u['last_login'], 'created_at': u['created_at']}


@bp.get('/api/users')
@require('admin')
def list_users():
    return jsonify(users=[_user_row(u) for u in db.q('SELECT * FROM users ORDER BY username')])


def _set_user_stations(uid, stations):
    db.x('DELETE FROM user_stations WHERE user_id = ?', (uid,))
    for s in stations or []:
        if isinstance(s, str) and len(s) <= 16:
            db.x('INSERT OR IGNORE INTO user_stations(user_id, station) VALUES (?,?)', (uid, s))


@bp.post('/api/users')
@require('admin')
def create_user():
    data = json_body()
    username = _str(data, 'username', 64, True, 'Username')
    if not USERNAME_RE.match(username):
        raise ApiError('Username may contain letters, digits and . _ @ - (3-64 characters).')
    role = data.get('role', 'viewer')
    if role not in ROLES:
        raise ApiError('Unknown role.')
    pw = data.get('password') or ''
    problem = security.password_problem(pw, username)
    if problem:
        raise ApiError(problem)
    if db.q1('SELECT id FROM users WHERE username = ?', (username,)):
        raise ApiError('That username is taken.')
    uid = db.x('INSERT INTO users(username, display_name, pw_hash, role, must_change_pw, created_at) VALUES (?,?,?,?,?,?)',
               (username, _str(data, 'display_name', 64) or username, security.hash_password(pw), role,
                1 if data.get('must_change_pw', True) else 0, time.time()))
    _set_user_stations(uid, data.get('stations'))
    audit('user.create', username, {'role': role})
    return jsonify(_user_row(db.q1('SELECT * FROM users WHERE id = ?', (uid,))))


@bp.put('/api/users/<int:uid>')
@require('admin')
def update_user(uid):
    data = json_body()
    u = db.q1('SELECT * FROM users WHERE id = ?', (uid,))
    if not u:
        raise ApiError('User not found.', 404)
    role = data.get('role', u['role'])
    if role not in ROLES:
        raise ApiError('Unknown role.')
    if u['role'] == 'admin' and role != 'admin' and db.q1("SELECT COUNT(*) AS n FROM users WHERE role='admin' AND disabled=0")['n'] <= 1:
        raise ApiError('You cannot remove the last administrator.')
    disabled = 1 if data.get('disabled', bool(u['disabled'])) else 0
    if uid == current_user()['id'] and (disabled or role != 'admin'):
        raise ApiError('You cannot disable or demote yourself.')
    db.x('UPDATE users SET display_name = ?, role = ?, disabled = ? WHERE id = ?',
         (_str(data, 'display_name', 64) or u['display_name'], role, disabled, uid))
    if data.get('password'):
        problem = security.password_problem(data['password'], u['username'])
        if problem:
            raise ApiError(problem)
        db.x('UPDATE users SET pw_hash = ?, must_change_pw = 1 WHERE id = ?', (security.hash_password(data['password']), uid))
        security.destroy_user_sessions(uid)
    if disabled:
        security.destroy_user_sessions(uid)
    if 'stations' in data:
        _set_user_stations(uid, data['stations'])
    audit('user.update', u['username'], {'role': role, 'disabled': bool(disabled)})
    return jsonify(_user_row(db.q1('SELECT * FROM users WHERE id = ?', (uid,))))


@bp.delete('/api/users/<int:uid>')
@require('admin')
def delete_user(uid):
    if uid == current_user()['id']:
        raise ApiError('You cannot delete yourself.')
    u = db.q1('SELECT * FROM users WHERE id = ?', (uid,))
    if not u:
        raise ApiError('User not found.', 404)
    if u['role'] == 'admin' and db.q1("SELECT COUNT(*) AS n FROM users WHERE role='admin'")['n'] <= 1:
        raise ApiError('You cannot delete the last administrator.')
    db.x('DELETE FROM users WHERE id = ?', (uid,))
    audit('user.delete', u['username'])
    return jsonify(ok=True)


@bp.get('/api/audit')
@require('admin')
def audit_log():
    off = max(0, int(request.args.get('offset', 0)))
    return jsonify(rows=db.q('SELECT * FROM audit ORDER BY id DESC LIMIT 100 OFFSET ?', (off,)))


# ===================================================================== settings / network
SETTING_KEYS = {'validate_with_dabmux': bool, 'live_apply': bool, 'dabmux_rc': str, 'supervisor_socket': str, 'supervisorctl': str, 'supervisor_conf': str, 'dabmux_restart': str,
                'supervisor_reload': str, 'supervisor_restart_cmd': str, 'supervisor_sudo': str,
                'run_commands': bool, 'levels_source': str, 'dabmux_mgmt': str, 'onair_edi': str,
                'silence_db': float, 'silence_secs': float, 'check_fs': bool, 'stats_dir': str,
                'encoder_user': str, 'session_hours': int, 'behind_proxy': bool, 'tool_paths': dict}


@bp.get('/api/settings')
@require('admin')
def get_settings():
    c = cfg()
    return jsonify({k: c.get(k) for k in SETTING_KEYS} | {'bind': c['bind'], 'port': c['port'],
                                                         'project_root': c.get('project_root'),
                                                         'mux_path': c.get('mux_path'),
                                                         'supervisor_paths': c.get('supervisor_paths')})


@bp.put('/api/settings')
@require('admin')
def put_settings():
    data = json_body()
    c = cfg()
    for k, typ in SETTING_KEYS.items():
        if k not in data:
            continue
        v = data[k]
        if v is None or v == '':
            c[k] = None if typ in (str, dict) else c.get(k)
            continue
        try:
            c[k] = typ(v) if typ is not dict else ({kk: str(vv) for kk, vv in v.items() if vv} if isinstance(v, dict) else {})
        except (TypeError, ValueError):
            raise ApiError(f'Invalid value for {k}.')
    if c.get('supervisor_reload') not in ('update', 'restart'):
        raise ApiError('After Apply must be "update" or "restart".')
    if c.get('supervisor_sudo') not in ('auto', 'always', 'never'):
        raise ApiError('supervisor_sudo must be auto, always or never.')
    if c.get('levels_source') not in ('dabmux', 'stats', 'both'):
        raise ApiError('levels_source must be dabmux, stats or both.')
    if c.get('dabmux_restart') and not re.match(r'^(auto|none|supervisor:\S+|systemd:\S+|command:.+)$', c['dabmux_restart']):
        raise ApiError('dabmux restart must be auto, none, supervisor:<program>, systemd:<unit> or command:<cmd>.')
    if c.get('dabmux_rc') and not re.match(r'^(\d{1,5}|tcp://[A-Za-z0-9.\-\[\]:]+:\d{1,5})$', c['dabmux_rc']):
        raise ApiError('odr-dabmux remote control must be a telnet port or tcp://host:port.')
    cfgmod.save(c)
    capabilities.invalidate()
    audit('settings.update', '', {k: data[k] for k in data if k in SETTING_KEYS and k != 'tool_paths'})
    return get_settings()


@bp.put('/api/network')
@require('admin')
def put_network():
    data = json_body()
    bind = data.get('bind')
    if bind not in ('127.0.0.1', '0.0.0.0', '::', '::1'):
        raise ApiError('Listen address must be 127.0.0.1 (this machine only) or 0.0.0.0 (all interfaces).')
    try:
        port = int(data.get('port'))
    except (TypeError, ValueError):
        raise ApiError('Port must be a number.')
    if not 1024 <= port <= 65535:
        raise ApiError('Port must be between 1024 and 65535.')
    if ws().configured:
        p = ws().live()
        clash = [i for i in checker.check(p, manager_port=port) if i['code'] == 'port-clash' and str(port) in i['message']]
        if clash:
            raise ApiError(clash[0]['message'])
    token = cfgmod.request_network_change(cfg(), bind, port)
    audit('network.change', f'{bind}:{port}')
    # restart in a moment so this response gets out first; systemd brings us back
    import threading
    threading.Timer(1.0, lambda: os._exit(3)).start()
    return jsonify(ok=True, token=token, revert_seconds=cfgmod.REVERT_SECONDS)


@bp.post('/api/network/confirm')
@require('admin')
def confirm_network():
    ok = cfgmod.confirm_network(cfg(), json_body().get('token'))
    if not ok:
        raise ApiError('Nothing to confirm (it may already have been reverted).', 409)
    audit('network.confirm', f'{cfg()["bind"]}:{cfg()["port"]}')
    return jsonify(ok=True)


@bp.get('/api/network/pending')
@require('admin')
def network_pending():
    import json as _json
    try:
        pend = _json.loads(cfgmod.pending_network_path(cfg()).read_text())
        return jsonify(pending=True, deadline=pend.get('deadline'), new=pend.get('new'), old=pend.get('old'))
    except (FileNotFoundError, ValueError):
        return jsonify(pending=False)


# ===================================================================== DMB
@bp.get('/api/dmb')
@require('viewer')
def dmb_status():
    from .. import dmb
    return jsonify(dmb.support(cfg()))


@bp.post('/api/dmb')
@require('editor')
def dmb_add():
    from .. import dmb
    data = json_body()
    res = _edit(lambda p: dmb.add_dmb_service(p, data, cfg()), f'add DMB service {data.get("label")}')
    return jsonify(ok=True, station=res['station'])


# ===================================================================== updates (Settings -> Updates)
UPDATE_STATUS = '/var/lib/odr-mux-manager-update/status.json'
UPDATE_CONF = '/etc/odr-mux-manager/update.conf'
COMMIT_FILE = '/opt/odr-mux-manager/COMMIT'


def _read(path, limit=65536):
    try:
        with open(path) as f:
            return f.read(limit)
    except OSError:
        return None


@bp.get('/api/updates')
@require('admin')
def update_status():
    import json as _json
    conf = _read(UPDATE_CONF) or ''
    kv = dict(l.split('=', 1) for l in conf.splitlines() if '=' in l)
    repo = kv.get('REPO_URL', '')
    repo = re.sub(r'^[a-z+]+://([^/@]*@)?', '', repo)        # never show credentials
    st = None
    raw = _read(UPDATE_STATUS)
    if raw:
        try:
            st = _json.loads(raw)
        except ValueError:
            st = None
    pending = os.path.exists(os.path.join(cfg()['state_dir'], 'update-request'))
    return jsonify(configured=bool(kv.get('REPO_URL') and kv.get('BRANCH')), repo=repo, branch=kv.get('BRANCH'),
                   version=__version__, commit=(_read(COMMIT_FILE) or '').strip() or None, status=st, pending=pending)


@bp.post('/api/updates')
@require('admin')
def request_update():
    action = json_body().get('action')
    if action not in ('check', 'apply'):
        raise ApiError('action must be check or apply.')
    if not os.path.exists(UPDATE_CONF):
        raise ApiError('Updates are not set up: install from a git checkout (git clone ... && sudo ./install.sh).', 409)
    path = os.path.join(cfg()['state_dir'], 'update-request')
    # the request only says check/apply; what gets installed comes from root-owned update.conf
    with open(path, 'w') as f:
        f.write(action + '\n')
    audit('update.' + action)
    return jsonify(ok=True)


# ===================================================================== patched odr-dabmux
DABMUX_STATUS = '/var/lib/odr-mux-manager-update/dabmux.json'


def _rc_features():
    """What the running odr-dabmux can do live (None when it cannot be reached)."""
    from ..livectl import RCError, RemoteControl
    try:
        rc = RemoteControl.from_project(ws().live(), cfg())
        if rc is None:
            return {'reachable': False, 'why': 'no remotecontrol section in the mux config'}
        f = rc.features()
        f.pop('modules', None)
        f['reachable'] = True
        return f
    except (RCError, OSError, RuntimeError) as e:
        return {'reachable': False, 'why': str(e)}


@bp.get('/api/dabmux')
@require('admin')
def dabmux_status():
    st = None
    raw = _read(DABMUX_STATUS)
    if raw:
        try:
            st = json.loads(raw)
        except ValueError:
            st = None
    pending = (_read(os.path.join(cfg()['state_dir'], 'update-request')) or '').strip()
    ar = current_app.config.get('DABMUX_RESTART')
    result = ar.result() if ar else None
    # the builder has run again since (e.g. the automatic rebuild after an update): that result is old news
    if result and st and (st.get('updated_at') or 0) > (result.get('at') or 0):
        result = None
    return jsonify(status=st, pending=pending.startswith('dabmux-') and pending, running=_rc_features() if ws().configured else None,
                   restart_after=bool(ar and ar.armed()), restart_result=result,
                   log=(_read('/var/lib/odr-mux-manager-update/dabmux-build.log', 1 << 20) or '')[-6000:])


@bp.post('/api/dabmux')
@require('admin')
def dabmux_request():
    action = json_body().get('action')
    if action not in ('status', 'build', 'latest', 'rollback'):
        raise ApiError('action must be status, build, latest or rollback.')
    if not os.path.exists('/usr/local/sbin/odr-mux-manager-dabmux'):
        raise ApiError('The odr-dabmux builder is not installed: run the installer again (sudo ./install.sh).', 409)
    path = os.path.join(cfg()['state_dir'], 'update-request')
    if os.path.exists(path):
        raise ApiError('Another update or build is waiting to run.', 409)
    ar = current_app.config.get('DABMUX_RESTART')
    restart = action != 'status' and json_body().get('restart', True) is not False and ar is not None
    if ar:
        ar.disarm()
        if restart:
            ar.arm(action)      # before the request, so the build can't finish before the marker exists
    with open(path, 'w') as f:
        f.write('dabmux-' + action + '\n')
    audit('dabmux.' + action, '', {'restart_when_done': restart})
    return jsonify(ok=True, restart_when_done=restart)


@bp.post('/api/dabmux/restart')
@require('admin')
def dabmux_restart():
    _need_project()
    try:
        log = ws().restart_dabmux()
    except Exception as e:
        raise ApiError(f'Restart failed: {e}')
    audit('dabmux.restart')
    return jsonify(ok=True, log=log)


# ===================================================================== processes (watchdog)
def wdog():
    return current_app.config.get('WATCHDOG')


def _need_wdog():
    if not wdog():
        raise ApiError('The watchdog is not available.')
    return wdog()


@bp.get('/api/processes')
@require('viewer')
def get_processes():
    """Every supervisor program, what it belongs to, and whether the watchdog looks after it."""
    _need_project()
    w = _need_wdog()
    live, draft = ws().live(), ws().draft()
    stations = live.stations()
    labels = {s['id']: s['label'] for s in draft.stations()}
    labels.update({s['id']: s['label'] for s in stations})
    for o in ops.offair_stations(draft) + ops.shared_stations(draft):
        labels.setdefault(o['id'], o['label'])
    watched = w.watched(stations)
    helpers = w.helpers()
    in_files = {h['name']: h for h in ops.helper_programs(draft)}
    live_files = {h['name'] for h in ops.helper_programs(live)}
    enc = {}
    for s in draft.stations():
        for k in ('audio_program', 'pad_program', 'dmb_program'):
            if s.get(k):
                enc[s[k]] = (s['id'], k.split('_')[0])
    # encoders of off-air stations, and second encoders on a station's port, belong to that station
    kinds = {'audioenc': 'audio', 'padenc': 'pad'}
    tools = {sec.program: tool_of(sec.argv) for sec in draft.programs()}
    for n, sid in ops.encoder_owners(draft).items():
        enc.setdefault(n, (sid, kinds.get(tools.get(n), 'dmb')))
    attached = {n for n, h in helpers.items() if h.get('station')}
    leftover = {x['name']: x for x in ops.leftover_encoders(draft, keep=attached)}
    try:
        procs, err = ws().supervisor().processes(), None
    except Exception as e:
        procs, err = {}, str(e)[:300]
    dp = draft.dabmux_program()
    dabmux = dp.program if dp is not None else None
    retry = w.status(procs)
    names = sorted(set(procs) | set(in_files) | set(enc) | set(helpers))
    rows = []
    for n in names:
        pi = procs.get(n)
        st_id, kind = enc.get(n, (None, None))
        h = helpers.get(n) or {}
        if kind is None:
            st_id = h.get('station')
            kind = 'dabmux' if n == dabmux else 'leftover' if n in leftover else 'helper' if (h or n in in_files) else 'other'
        conf = in_files.get(n)
        desc = ''
        if pi:
            desc = pi.get('description')
        elif conf and n not in live_files:
            desc = 'added; goes live with Apply'
        elif not err:
            desc = ('not running: supervisord has not loaded it (its file is not in supervisord\'s [include], '
                    'or supervisor was not told to re-read it)')
        rows.append({
            'name': n, 'kind': kind, 'station': st_id, 'station_label': labels.get(st_id) if st_id else None,
            'state': pi['statename'] if pi else ('NOT LOADED' if not err else None),
            'description': desc, 'leftover': (leftover.get(n) or {}).get('why'),
            'start': pi.get('start') if pi else None,
            'watched': n in watched or (kind in ('audio', 'pad', 'dmb')), 'watch': bool(h.get('watch')),
            'in_config': conf is not None,
            'config': {**conf, 'command': mask(conf['command'])} if conf else None,
            'retry': retry.get(n)})
    st_list = [{'id': s['id'], 'label': s['label']} for s in draft.stations()]
    st_list += [{'id': o['id'], 'label': o['label'] + ' (off air)'} for o in ops.offair_stations(draft)]
    d = w.load()
    return jsonify(programs=rows, supervisor_error=err, stations=st_list,
                   files=list(draft.sups.keys()), default_user=draft.settings.get('encoder_user') or '',
                   settings={'enabled': d['enabled'], 'nodata_secs': d['nodata_secs']}, log=d['log'][:60])


@bp.put('/api/processes/settings')
@require('editor')
def put_process_settings():
    data = json_body()
    try:
        res = _need_wdog().settings(enabled=data.get('enabled'), nodata_secs=data.get('nodata_secs'))
    except (TypeError, ValueError) as e:
        raise ApiError(str(e) or 'Invalid value.')
    audit('watchdog.settings', json.dumps(res))
    return jsonify(res)


def _proc_name(name):
    if not re.match(r'^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,120}$', name or ''):
        raise ApiError('Invalid program name.')
    return name


@bp.put('/api/processes/<name>/attach')
@require('editor')
def attach_process(name):
    """Attach a program to a station and/or let the watchdog restart it."""
    _proc_name(name)
    data = json_body()
    station = str(data.get('station') or '') or None
    if station and station not in {s['id'] for s in ws().draft().stations()} and not ops.is_off_air(ws().draft(), station):
        raise ApiError('Unknown station.')
    _need_wdog().set_helper(name, station, bool(data.get('watch')))
    audit('watchdog.attach', f'{name} station={station} watch={bool(data.get("watch"))}')
    return jsonify(ok=True)


@bp.post('/api/processes/<name>/<action>')
@require('editor')
def process_action(name, action):
    _proc_name(name)
    if action not in ('start', 'stop', 'restart'):
        raise ApiError('Unknown action.', 404)
    try:
        getattr(ws().supervisor(), action)(name)
    except Exception as e:
        raise ApiError(f'{action.capitalize()} failed: {e}', 502)
    audit(f'process.{action}', name)
    return jsonify(ok=True)


@bp.get('/api/processes/<name>/log')
@require('viewer')
def process_log(name):
    _proc_name(name)
    try:
        text = ws().supervisor().tail(name, 12000)
    except Exception as e:
        raise ApiError(f'Cannot read the log from supervisor: {e}', 502)
    return jsonify(text=mask(text))


def _helper_body(name):
    data = json_body()
    prev = next((h for h in ops.helper_programs(ws().draft()) if h['name'] == name), None)
    if prev and data.get('command'):
        data['command'] = unmask(str(data['command']), prev['command'])
    return data


@bp.post('/api/processes')
@require('editor')
def create_process():
    """Add a helper program to one of the mux's supervisor files (staged; it starts on Apply)."""
    data = json_body()
    name = str(data.get('name') or '').strip()
    _edit(lambda p: ops.save_helper(p, name, data, create=True), f'add program {name}')
    if data.get('station') or data.get('watch', True):
        _need_wdog().set_helper(name, str(data.get('station') or '') or None, bool(data.get('watch', True)))
    return jsonify(ok=True)


@bp.put('/api/processes/<name>')
@require('editor')
def update_process(name):
    _proc_name(name)
    data = _helper_body(name)
    _edit(lambda p: ops.save_helper(p, name, data, create=False), f'change program {name}')
    return jsonify(ok=True)


@bp.post('/api/processes/remove-leftovers')
@require('editor')
def remove_leftover_encoders():
    """Delete every encoder no station uses (staged; supervisor stops them on Apply)."""
    w = wdog()
    attached = {n for n, h in (w.helpers() if w else {}).items() if h.get('station')}
    res = _edit(lambda p: ops.remove_programs(p, [x['name'] for x in ops.leftover_encoders(p, keep=attached)]),
                'remove left-over encoders')
    if not res['removed']:
        raise ApiError('There are no left-over encoders.')
    if w:
        w.forget(res['removed'])
    audit('processes.remove_leftovers', ', '.join(res['removed']))
    return jsonify(ok=True, removed=res['removed'])


@bp.delete('/api/processes/<name>')
@require('editor')
def delete_process(name):
    """Delete a helper program from the mux's supervisor files (staged; stopped on Apply)."""
    _proc_name(name)
    res = _edit(lambda p: ops.remove_programs(p, [name]), f'remove program {name}')
    if not res['removed']:
        raise ApiError(f'{name} is not in the mux\'s supervisor files.')
    if wdog():
        wdog().forget([name])
    return jsonify(ok=True)


from . import nowplaying_api  # noqa: E402,F401  (registers its routes on bp)
