import json
import shutil
import time
from pathlib import Path

import pytest

from odr_mux import config as cfgmod, db
from odr_mux.web import create_app
from odr_mux.workspace import Workspace

FIX = Path(__file__).parent / 'fixtures'
H = {'X-Requested-With': 'odr-mux'}


@pytest.fixture()
def env(tmp_path):
    root = tmp_path / 'dab'
    shutil.copytree(FIX / 'mp2', root)
    state = tmp_path / 'state'
    state.mkdir()
    cfg = dict(cfgmod.DEFAULTS)
    cfg.update(_path=str(tmp_path / 'config.json'), state_dir=str(state), project_root=str(root),
               mux_path=str(root / 'conf.mux'), supervisor_paths=[str(root / 'supervisor' / 'odr-encoders.conf')],
               run_commands=False, check_fs=False, validate_with_dabmux=False)
    db.init(str(state / 'manager.db'))
    from odr_mux import security
    security.setup_limiter.hits.clear()   # every test runs setup and logs in from the same 'IP'
    security.login_limiter.hits.clear()
    (state / 'setup-token').write_text('tok123')
    ws = Workspace(cfg)
    app = create_app(cfg, ws, None)
    return app, cfg, root


def login(app, user, pw):
    c = app.test_client()
    r = c.post('/api/login', json={'username': user, 'password': pw}, headers=H)
    assert r.status_code == 200, r.json
    csrf = c.get('/api/state').json['csrf']
    return c, {**H, 'X-CSRF-Token': csrf}


def test_setup_roles_and_station_scoping(env):
    app, cfg, root = env
    c = app.test_client()
    assert c.get('/api/state').json['setup_required']
    r = c.post('/api/setup', json={'token': 'wrong', 'username': 'admin', 'password': 'a-long-password-1'}, headers=H)
    assert r.status_code == 403
    r = c.post('/api/setup', json={'token': 'tok123', 'username': 'admin', 'password': 'a-long-password-1'}, headers=H)
    assert r.status_code == 200
    a, ah = login(app, 'admin', 'a-long-password-1')
    # station monitor for RTE Radio 1 (SId 0x2501) only
    r = a.post('/api/users', json={'username': 'rte1', 'password': 'station-pass-123', 'role': 'station',
                                   'stations': ['2501'], 'must_change_pw': False}, headers=ah)
    assert r.status_code == 200
    a.post('/api/users', json={'username': 'viewer', 'password': 'read-only-pass-123', 'role': 'viewer',
                               'must_change_pw': False}, headers=ah)
    s, sh = login(app, 'rte1', 'station-pass-123')
    ov = s.get('/api/overview').json
    assert [x['label'] for x in ov['stations']] == ['RTE Radio 1']
    assert 'cu_segments' not in ov and 'inputuri' not in ov['stations'][0]
    for path in ('/api/stations', '/api/raw', '/api/settings', '/api/checks', '/api/monitor/2502/log'):
        assert s.get(path).status_code == 403, path
    # viewer: read-only
    v, vh = login(app, 'viewer', 'read-only-pass-123')
    assert v.get('/api/stations').status_code == 200
    assert v.put('/api/ensemble', json={'label': 'X'}, headers=vh).status_code == 403
    # csrf required for writes
    assert a.put('/api/ensemble', json={'label': 'X'}, headers=H).status_code == 403


def test_secret_is_masked_and_preserved(env):
    app, cfg, root = env
    c = app.test_client()
    c.post('/api/setup', json={'token': 'tok123', 'username': 'admin', 'password': 'a-long-password-1'}, headers=H)
    a, ah = login(app, 'admin', 'a-long-password-1')
    st = a.get('/api/stations/2511').json
    assert 'REDACTED_TEST_KEY' not in json.dumps(st) and st['encoder']['input_has_secret']
    raw = a.get('/api/raw').json
    assert 'REDACTED_TEST_KEY' not in json.dumps(raw)
    # saving the masked URL back keeps the real key
    r = a.put('/api/stations/2511', json={'encoder': {'input': st['encoder']['input'], 'silence': 30}}, headers=ah)
    assert r.status_code == 200
    assert a.post('/api/apply', json={'force': True}, headers=ah).status_code == 200
    text = (root / 'supervisor' / 'odr-encoders.conf').read_text()
    assert 'skey=REDACTED_TEST_KEY' in text and '--silence=30' in text


def test_apply_blocked_by_errors_then_forced(env):
    app, cfg, root = env
    c = app.test_client()
    c.post('/api/setup', json={'token': 'tok123', 'username': 'admin', 'password': 'a-long-password-1'}, headers=H)
    a, ah = login(app, 'admin', 'a-long-password-1')
    a.put('/api/ensemble', json={'label': 'MPBNL DAB2 test'}, headers=ah)
    r = a.post('/api/apply', json={}, headers=ah)
    assert r.status_code == 409 and r.json['blocked']        # the MP2 fixture is over capacity
    r = a.post('/api/apply', json={'force': True}, headers=ah)
    assert r.status_code == 200 and r.json['ok']
    assert 'MPBNL DAB2 test' in (root / 'conf.mux').read_text()
    assert a.get('/api/draft').json['pending'] is False
    assert a.get('/api/backups').json['backups']


def test_network_change_reverts_unless_confirmed(tmp_path):
    cfg = dict(cfgmod.DEFAULTS)
    cfg.update(_path=str(tmp_path / 'c.json'), state_dir=str(tmp_path), bind='127.0.0.1', port=8092)
    tok = cfgmod.request_network_change(cfg, '0.0.0.0', 8093)
    assert json.load(open(tmp_path / 'c.json'))['port'] == 8093
    pend = cfgmod.startup_pending(cfg)              # first start on the new address: clock starts
    assert pend['deadline'] > time.time()
    # simulate the deadline passing
    p = cfgmod.pending_network_path(cfg)
    d = json.loads(p.read_text())
    d['deadline'] = time.time() - 1
    p.write_text(json.dumps(d))
    assert cfgmod.startup_pending(cfg) == {'reverted': True}
    saved = json.load(open(tmp_path / 'c.json'))
    assert (saved['bind'], saved['port']) == ('127.0.0.1', 8092)
    # confirmed change sticks
    tok = cfgmod.request_network_change(cfg, '0.0.0.0', 8093)
    cfgmod.startup_pending(cfg)
    assert not cfgmod.confirm_network(cfg, 'wrong')
    assert cfgmod.confirm_network(cfg, tok)
    assert cfgmod.startup_pending(cfg) is None


def test_changing_service_ids_keeps_working(tmp_path):
    # a new SId changes the station key: the data-service save (which also updates the attached
    # stations) and the station save must not look the old key up afterwards ("not found")
    root = tmp_path / 'dab'
    shutil.copytree(FIX / 'mpbnl', root)
    state = tmp_path / 'state'
    state.mkdir()
    cfg = dict(cfgmod.DEFAULTS)
    cfg.update(_path=str(tmp_path / 'config.json'), state_dir=str(state), project_root=str(root),
               mux_path=str(root / 'conf.mux'), supervisor_paths=[str(root / 'supervisor' / 'ODR-encoders.conf')],
               run_commands=False, check_fs=False, validate_with_dabmux=False)
    db.init(str(state / 'manager.db'))
    from odr_mux import security
    security.setup_limiter.hits.clear()   # every test runs setup and logs in from the same 'IP'
    security.login_limiter.hits.clear()
    (state / 'setup-token').write_text('tok123')
    app = create_app(cfg, Workspace(cfg), None)
    app.test_client().post('/api/setup', json={'token': 'tok123', 'username': 'admin', 'password': 'a-long-password-1'}, headers=H)
    a, ah = login(app, 'admin', 'a-long-password-1')
    sts = a.get('/api/stations').json['stations']
    data = next(s for s in sts if s['kind'] == 'data')
    audio = next(s for s in sts if s['kind'] == 'audio')
    r = a.put(f'/api/data-services/{data["id"]}', json={'service': {'label': data['label'], 'id': '0xE1FFFF02', 'ecc': '0xE1'},
                                                         'attached': []}, headers=ah)
    assert r.status_code == 200, r.json
    assert a.get('/api/stations/E1FFFF02').json['service']['ecc'] == '0xE1'
    r = a.put(f'/api/stations/{audio["id"]}', json={'service': {'label': audio['label'], 'id': '0x2FE1', 'ecc': '0xE1'}}, headers=ah)
    assert r.status_code == 200 and r.json['id'] == '2FE1'
    assert a.get('/api/stations/2FE1').json['service']['ecc'] == '0xE1'


def test_linking_dynpty_and_dabmux_endpoints(env):
    app, cfg, root = env
    c = app.test_client()
    c.post('/api/setup', json={'token': 'tok123', 'username': 'admin', 'password': 'a-long-password-1'}, headers=H)
    a, ah = login(app, 'admin', 'a-long-password-1')
    # other multiplex + a station's FM / DAB entries
    r = a.put('/api/linkage/muxes', json={'muxes': [{'label': 'Regional', 'eid': 'CFCB', 'channels': ['5a', '11C']}]}, headers=ah)
    assert r.status_code == 200, r.json
    assert r.json['muxes'] == [{'eid': '0xCFCB', 'channels': ['5A', '11C'], 'adjacent': True, 'continuity': True, 'label': 'Regional'}]
    sid = a.get('/api/stations').json['stations'][0]['id']
    r = a.put(f'/api/stations/{sid}/linkage', json={'fm': '88.2 101,1', 'dab': [{'eid': '0xCFCB'}]}, headers=ah)
    assert r.status_code == 200, r.json
    assert r.json['stations'][sid]['fm'] == ['88.2', '101.1']
    assert a.put(f'/api/stations/{sid}/linkage', json={'fm': '200'}, headers=ah).status_code == 400
    d = a.get('/api/draft').json
    assert d['plan']['live'] is True             # linking only: goes on air with reload_linking
    # dynamic PTY config
    r = a.put(f'/api/stations/{sid}/dynpty', json={'enabled': True, 'url': 'http://127.0.0.1:9/x', 'path': 'a.b',
                                                   'rules': [{'match': 'news', 'pty': 1}], 'interval': 1}, headers=ah)
    assert r.status_code == 200 and r.json['config']['interval'] == 5
    assert a.put(f'/api/stations/{sid}/dynpty', json={'enabled': True, 'url': 'ftp://x'}, headers=ah).status_code == 400
    r = a.post(f'/api/stations/{sid}/dynpty/test', json={'url': 'http://127.0.0.1:9/x'}, headers=ah)
    assert r.status_code == 200 and not r.json['ok']
    # odr-dabmux card: status works without the builder; requests need it installed
    assert a.get('/api/dabmux').status_code == 200
    assert a.post('/api/dabmux', json={'action': 'rm -rf'}, headers=ah).status_code == 400


def test_schedule_endpoints(env):
    app, cfg, root = env
    c = app.test_client()
    c.post('/api/setup', json={'token': 'tok123', 'username': 'admin', 'password': 'a-long-password-1'}, headers=H)
    a, ah = login(app, 'admin', 'a-long-password-1')
    d = a.get('/api/schedule').json
    assert d['events'] == [] and d['stations']
    sid = d['stations'][0]['id']
    ev = {'name': 'Late show', 'repeat': 'weekly', 'days': [5, 6], 'start': '22:00', 'end': '23:30',
          'actions': [{'type': 'label', 'station': sid, 'label': 'Late Show'},
                      {'type': 'source', 'station': sid, 'input': 'https://u:secret@example.com/live?key=abc'}]}
    assert a.post('/api/schedule', json={**ev, 'start': '25:00'}, headers=ah).status_code == 400
    assert a.post('/api/schedule', json={**ev, 'actions': [{'type': 'label', 'station': sid, 'label': 'x' * 17}]},
                  headers=ah).status_code == 400
    r = a.post('/api/schedule', json=ev, headers=ah)
    assert r.status_code == 200, r.json
    eid = r.json['id']
    got = a.get('/api/schedule').json['events'][0]
    assert got['next'] and 'secret' not in json.dumps(got) and 'abc' not in json.dumps(got)
    # saving it back masked keeps the real source
    r = a.put(f'/api/schedule/{eid}', json={**got, 'name': 'Late show 2'}, headers=ah)
    assert r.status_code == 200
    stored = app.config['SCHEDULER'].event(eid)
    assert stored['name'] == 'Late show 2' and 'secret' in stored['actions'][1]['input']
    assert a.post('/api/schedule/nope/start', headers=ah).status_code == 404
    assert a.delete(f'/api/schedule/{eid}', headers=ah).status_code == 200
    assert a.get('/api/schedule').json['events'] == []


def test_off_air_station_can_be_edited(env):
    app, cfg, root = env
    c = app.test_client()
    c.post('/api/setup', json={'token': 'tok123', 'username': 'admin', 'password': 'a-long-password-1'}, headers=H)
    a, ah = login(app, 'admin', 'a-long-password-1')
    st = a.get('/api/stations').json['stations'][0]
    sid = st['id']
    assert a.post(f'/api/stations/{sid}/offair', headers=ah).status_code == 200
    off = a.get('/api/stations').json['offair']
    since = off[0]['since']
    r = a.get(f'/api/stations/{sid}')
    assert r.status_code == 200 and r.json['offair'] is True and r.json['offair_since'] == since
    # label and bitrate change while it is off air: it stays off air, same since, edit kept
    r = a.put(f'/api/stations/{sid}', json={'service': {'label': 'Night Time'}, 'subchannel': {'bitrate': 48}}, headers=ah)
    assert r.status_code == 200, r.json
    assert r.json['offair'] is True and r.json['label'] == 'Night Time' and r.json['bitrate'] == 48
    lst = a.get('/api/stations').json
    assert sid not in [s['id'] for s in lst['stations']]
    assert lst['offair'] == [{**off[0], 'label': 'Night Time', 'bitrate': 48, 'cu': lst['offair'][0]['cu']}]
    # linking, too
    r = a.put(f'/api/stations/{sid}/linkage', json={'fm': '99.1'}, headers=ah)
    assert r.status_code == 200, r.json
    assert r.json['stations'][sid]['fm'] == ['99.1']
    assert a.get('/api/linkage').json['stations'].get(sid) is None       # not on air
    assert a.get(f'/api/linkage?station={sid}').json['stations'][sid]['fm'] == ['99.1']
    # a new SId moves the off-air entry along
    other = lst['stations'][0]['id']
    r = a.put(f'/api/stations/{sid}', json={'service': {'id': '0x' + other}}, headers=ah)
    assert r.status_code == 400 and 'already uses' in r.json['error']   # would clash once back on air
    r = a.put(f'/api/stations/{sid}', json={'service': {'id': '0x2EEE'}}, headers=ah)
    assert r.status_code == 200, r.json
    nid = r.json['id']
    assert r.json['offair'] and [o['id'] for o in a.get('/api/stations').json['offair']] == [nid]
    # back on air with the edits (the fixture is over-full, so straight on the draft)
    from odr_mux import ops
    p = app.config['WS'].draft()
    ops.put_on_air(p, nid, check=False)
    s2 = p.station(nid)
    assert s2['label'] == 'Night Time' and s2['bitrate'] == 48 and p.service(s2['service_uid']).get('id') == '0x2EEE'
    assert ops.POS not in p.mux.dumps()
    assert 'odr-mux-manager' not in (root / 'conf.mux').read_text()       # nothing applied yet


def test_dls_text_and_slides_from_the_page(env, tmp_path):
    import base64
    app, cfg, root = env
    c = app.test_client()
    c.post('/api/setup', json={'token': 'tok123', 'username': 'admin', 'password': 'a-long-password-1'}, headers=H)
    a, ah = login(app, 'admin', 'a-long-password-1')
    st = next(s for s in a.get('/api/stations').json['stations'] if s['pad_program'])
    sid = st['id']
    pad = tmp_path / 'pad'
    r = a.put(f'/api/stations/{sid}', json={'pad': {'slide_dir': str(pad / 'slide'), 'dls_files': [str(pad / 'INFO.dls')]}}, headers=ah)
    assert r.status_code == 200, r.json
    r = a.get(f'/api/stations/{sid}/pad-content').json
    assert r['dls_file'] == str(pad / 'INFO.dls') and r['dls'] is None and r['slides'] is None
    r = a.put(f'/api/stations/{sid}/pad-content/dls', json={'text': '  Test   transmission\n'}, headers=ah)
    assert r.status_code == 200 and r.json['dls']['text'] == 'Test transmission'
    assert (pad / 'INFO.dls').read_text() == 'Test transmission\n'
    assert a.put(f'/api/stations/{sid}/pad-content/dls', json={'text': 'x' * 129}, headers=ah).status_code == 400
    png = b'\x89PNG\r\n\x1a\n' + b'\0' * 64
    up = lambda name, data: a.post(f'/api/stations/{sid}/pad-content/slides', json={'name': name, 'data': base64.b64encode(data).decode()}, headers=ah)
    r = up('test card.png', png)
    assert r.status_code == 200, r.json
    assert [x['name'] for x in r.json['slides']] == ['test card.png'] and (pad / 'slide' / 'test card.png').read_bytes() == png
    assert not [p for p in (pad / 'slide').iterdir() if p.name.startswith('.')]          # no temp file left
    assert up('../evil.png', png).status_code == 200                                 # stored by its base name
    assert not (pad / 'evil.png').exists() and (pad / 'slide' / 'evil.png').exists()
    assert up('x.png', b'GIF89a').status_code == 400
    assert up('x.sh', png).status_code == 400
    assert up('.hidden.png', png).status_code == 400
    assert a.get(f'/api/stations/{sid}/pad-content/slides/test%20card.png').data == png
    r = a.delete(f'/api/stations/{sid}/pad-content/slides/test%20card.png', headers=ah)
    assert r.status_code == 200 and not (pad / 'slide' / 'test card.png').exists()
    # viewers look; station users write for their own station only
    a.post('/api/users', json={'username': 'viewer', 'password': 'read-only-pass-123', 'role': 'viewer', 'must_change_pw': False}, headers=ah)
    r = a.post('/api/users', json={'username': 'stn', 'password': 'station-pass-123', 'role': 'station', 'stations': [sid], 'must_change_pw': False}, headers=ah)
    assert r.status_code == 200, r.json
    v, vh = login(app, 'viewer', 'read-only-pass-123')
    assert v.get(f'/api/stations/{sid}/pad-content').status_code == 200
    assert v.put(f'/api/stations/{sid}/pad-content/dls', json={'text': 'no'}, headers=vh).status_code == 403
    t, th = login(app, 'stn', 'station-pass-123')
    assert t.put(f'/api/stations/{sid}/pad-content/dls', json={'text': 'Ours'}, headers=th).status_code == 200
    other = next(s['id'] for s in a.get('/api/stations').json['stations'] if s['id'] != sid)
    assert t.put(f'/api/stations/{other}/pad-content/dls', json={'text': 'no'}, headers=th).status_code == 403


def test_share_audio_endpoints(env):
    app, cfg, root = env
    c = app.test_client()
    c.post('/api/setup', json={'token': 'tok123', 'username': 'admin', 'password': 'a-long-password-1'}, headers=H)
    a, ah = login(app, 'admin', 'a-long-password-1')
    sts = [s for s in a.get('/api/stations').json['stations'] if s['kind'] == 'audio']
    host, reg = sts[0], sts[1]
    assert a.post(f'/api/stations/{reg["id"]}/share', json={'with': reg['id']}, headers=ah).status_code == 400
    r = a.post(f'/api/stations/{reg["id"]}/share', json={'with': host['id']}, headers=ah)
    assert r.status_code == 200, r.json
    d = a.get('/api/stations').json
    assert reg['id'] not in [s['id'] for s in d['stations']] and not d['offair']
    assert [(o['id'], o['with']) for o in d['shared']] == [(reg['id'], host['id'])]
    s = a.get(f'/api/stations/{reg["id"]}').json
    assert s['sharing']['with'] == host['id'] and s['offair'] is False
    # edits while it shares keep it sharing
    r = a.put(f'/api/stations/{reg["id"]}', json={'service': {'pty': '4'}}, headers=ah)
    assert r.status_code == 200 and r.json['sharing'] and r.json['service']['pty'] == '4'
    # the host can't go off air under it
    assert a.post(f'/api/stations/{host["id"]}/offair', headers=ah).status_code == 400
    # own audio again
    r = a.post(f'/api/stations/{reg["id"]}/onair', headers=ah)
    assert r.status_code == 200 or 'Not enough room' in r.json['error']     # the fixture mux is over-full


def test_announcement_start_stop_live(env):
    import socket
    import threading
    app, cfg, root = env
    c = app.test_client()
    r = c.post('/api/setup', json={'token': 'tok123', 'username': 'admin', 'password': 'a-long-password-1'}, headers=H)
    assert r.status_code == 200, r.json
    a, ah = login(app, 'admin', 'a-long-password-1')
    mux = root / 'conf.mux'
    sub = next(l.split('{')[0].strip() for l in mux.read_text().split('subchannels {', 1)[1].splitlines() if '{' in l)
    mux.write_text(mux.read_text().replace('ensemble {', 'ensemble {\n    announcements {\n        news {\n'
                                           f'            cluster 1\n            flags {{\n                News true\n            }}\n'
                                           f'            subchannel {sub}\n        }}\n    }}', 1))
    state = {'active': '0'}
    cmds = []
    srv = socket.socket()
    srv.bind(('127.0.0.1', 0))
    srv.listen(4)

    def run():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            with c:
                c.sendall(b'banner\n> ')
                for line in c.makefile('rb'):
                    line = line.decode().strip()
                    if line == 'quit':
                        break
                    cmds.append(line)
                    p = line.split()
                    if p[0] == 'get':
                        rep = state.get(p[2], '0') if p[1] == 'news' else 'Module not found'
                    else:
                        state[p[2]] = p[3]
                        rep = 'ok'
                    c.sendall(rep.encode() + b'> ')
    threading.Thread(target=run, daemon=True).start()
    try:
        cfg['dabmux_rc'] = str(srv.getsockname()[1])
        r = a.get('/api/announcements/live')
        assert r.status_code == 200, r.json
        assert r.json['clusters'][0]['name'] == 'news' and r.json['clusters'][0]['flags'] == ['News']
        assert r.json['clusters'][0]['active'] is False
        r = a.post('/api/announcements/news', json={'active': True, 'minutes': 5}, headers=ah)
        assert r.status_code == 200 and r.json['clusters'][0]['active'] is True, r.json
        assert 'set news active 1' in cmds and 'set news stop_in 300000' in cmds
        assert a.post('/api/announcements/news', json={'active': False}, headers=ah).json['clusters'][0]['active'] is False
        assert a.post('/api/announcements/nope', json={'active': True}, headers=ah).status_code == 404
        assert a.post('/api/announcements/news', json={'active': True, 'minutes': 999}, headers=ah).status_code == 400
    finally:
        srv.close()


def _admin(env):
    app, cfg, root = env
    app.test_client().post('/api/setup', json={'token': 'tok123', 'username': 'admin', 'password': 'a-long-password-1'}, headers=H)
    return login(app, 'admin', 'a-long-password-1')


def test_cu_map_preview_and_save(env):
    app, cfg, root = env
    a, ah = _admin(env)
    # the test mux is over-full (1073 CU): take some stations out so it fits
    m = a.get('/api/cu-map').json
    while m['used'] > 800:
        last = max((s for s in m['subchannels'] if s['station']), key=lambda s: s['uid'])
        assert a.delete(f"/api/stations/{last['station']}", headers=ah).status_code == 200
        m = a.get('/api/cu-map').json
    assert m['total'] == 864 and m['subchannels'] and m['used'] <= 864
    if m['error']:
        pytest.skip(m['error'])
    first = min(m['subchannels'], key=lambda s: s['start'])
    others = [s for s in m['subchannels'] if s['uid'] != first['uid']]
    p = a.post('/api/cu-map/preview', json={'positions': {first['uid']: 'end'}}, headers=ah).json
    new = {s['uid']: s for s in p['subchannels']}
    assert not p['error'] and new[first['uid']]['start'] == 864 - first['cu']
    assert first['uid'] in {x['uid'] for x in p['moves']} or first['live_start'] is None
    # a fixed position on top of another fixed one is refused
    clash = a.post('/api/cu-map/preview', json={'positions': {first['uid']: '0', others[0]['uid']: '0'}}, headers=ah).json
    assert clash['error']
    assert a.put('/api/cu-map', json={'positions': {first['uid']: '0', others[0]['uid']: '0'}}, headers=ah).status_code == 400
    assert a.post('/api/cu-map/preview', json={'positions': {first['uid']: '900'}}, headers=ah).status_code == 400
    r = a.put('/api/cu-map', json={'positions': {first['uid']: 'end'}}, headers=ah)
    assert r.status_code == 200 and r.json['draft']
    assert [s for s in r.json['subchannels'] if s['uid'] == first['uid']][0]['pinned'] == 'end'
    # viewers can look, not change
    a.post('/api/users', json={'username': 'viewer', 'password': 'read-only-pass-123', 'role': 'viewer', 'must_change_pw': False}, headers=ah)
    v, vh = login(app, 'viewer', 'read-only-pass-123')
    assert v.get('/api/cu-map').status_code == 200
    assert v.put('/api/cu-map', json={'positions': {first['uid']: ''}}, headers=vh).status_code == 403


def test_dashboard_is_scoped(env):
    app, cfg, root = env
    a, ah = _admin(env)
    d = a.get('/api/dashboard').json
    assert d['cu_total'] == 864 and len(d['stations']) > 1
    assert all({'state', 'pty_name', 'announcement', 'levels'} <= set(s) for s in d['stations'])
    a.post('/api/users', json={'username': 'rte1', 'password': 'station-pass-123', 'role': 'station',
                               'stations': ['2501'], 'must_change_pw': False}, headers=ah)
    s, sh = login(app, 'rte1', 'station-pass-123')
    d = s.get('/api/dashboard').json
    assert [x['id'] for x in d['stations']] == ['2501'] and 'cu_used' not in d


def test_setup_backup_restores_into_the_draft(env):
    import io
    import zipfile
    app, cfg, root = env
    a, ah = _admin(env)
    a.put('/api/stations/2501/dynpty', json={'enabled': True, 'url': 'http://127.0.0.1:9/now.json', 'path': 'type',
                                             'rules': [{'match': 'News', 'pty': 1}]}, headers=ah)
    r = a.get('/api/setup-backup')
    assert r.status_code == 200 and r.headers['Content-Type'] == 'application/zip'
    z = zipfile.ZipFile(io.BytesIO(r.data))
    blob = b''.join(z.read(n) for n in z.namelist())
    assert b'REDACTED_TEST_KEY' not in blob and 'state/dynpty.json' in z.namelist()
    assert a.get('/api/setup-backup?keys=1').data.count(b'REDACTED_TEST_KEY') == 0  # (zip-compressed)
    with_keys = zipfile.ZipFile(io.BytesIO(a.get('/api/setup-backup?keys=1').data))
    assert any(b'REDACTED_TEST_KEY' in with_keys.read(n) for n in with_keys.namelist())
    # the live config changes after the backup, and the PTY rule goes
    mux = root / 'conf.mux'
    orig = mux.read_text()
    mux.write_text(orig.replace('RTE Radio 1', 'Changed Name', 1))
    a.put('/api/stations/2501/dynpty', json={'enabled': False}, headers=ah)
    info = a.post('/api/setup-backup/inspect', data=r.data, headers={**ah, 'Content-Type': 'application/zip'}).json
    assert info['configured'] and info['dynpty'] == 1 and info['masked_keys'] >= 1
    assert info['target']['mux'] == str(mux) and all(x['path'] for x in info['target']['sups'])
    res = a.post('/api/setup-backup/restore', json={'parts': {'config': True, 'dynpty': True}}, headers=ah).json
    assert res['ok'] and res['draft']['pending'], res
    assert 'Changed Name' in mux.read_text()           # nothing on disk changes before Apply
    t = app.config['WS'].draft().texts()
    assert 'RTE Radio 1' in t['mux'] and 'Changed Name' not in t['mux']
    assert any('REDACTED_TEST_KEY' in x for x in [t['mux'], *t['sups'].values()])   # key came back from this server
    assert a.get('/api/stations/2501/dynpty').json['config']['enabled']
    # rubbish is refused
    bad = a.post('/api/setup-backup/inspect', data=b'not a zip', headers={**ah, 'Content-Type': 'application/zip'})
    assert bad.status_code == 400


def test_setup_backup_restores_on_a_new_server(env, tmp_path):
    app, cfg, root = env
    a, ah = _admin(env)
    data = a.get('/api/setup-backup?users=1').data
    # a second, empty server
    state2 = tmp_path / 'state2'
    state2.mkdir()
    cfg2 = dict(cfgmod.DEFAULTS)
    cfg2.update(_path=str(tmp_path / 'config2.json'), state_dir=str(state2), run_commands=False, check_fs=False,
                validate_with_dabmux=False)
    db.init(str(state2 / 'manager.db'))
    (state2 / 'setup-token').write_text('tok123')
    app2 = create_app(cfg2, Workspace(cfg2), None)
    app2.test_client().post('/api/setup', json={'token': 'tok123', 'username': 'boss', 'password': 'a-long-password-2'}, headers=H)
    b, bh = login(app2, 'boss', 'a-long-password-2')
    info = b.post('/api/setup-backup/inspect', data=data, headers={**bh, 'Content-Type': 'application/zip'}).json
    assert not info['configured'] and info['users'] == 1
    dest = tmp_path / 'newdab'
    dest.mkdir()
    res = b.post('/api/setup-backup/restore', json={'parts': {'config': True, 'users': True}, 'root': str(dest)}, headers=bh)
    assert res.status_code == 200, res.json
    assert cfg2['project_root'] == str(dest) and (dest / 'conf.mux').exists()
    assert str(root) not in (dest / 'conf.mux').read_text() + ''.join(p.read_text() for p in dest.rglob('*.conf'))
    assert any('stream key' in n for n in res.json['notes'])
    assert len(b.get('/api/stations').json['stations']) > 1
    login(app2, 'admin', 'a-long-password-1')          # the old server's admin came across
    # from now on a restore here goes into the draft
    assert b.post('/api/setup-backup/inspect', data=data, headers={**bh, 'Content-Type': 'application/zip'}).json['configured']


def test_old_restart_result_is_hidden_after_a_newer_build(env, tmp_path, monkeypatch):
    import odr_mux.web.api as api_mod
    from odr_mux.dabmuxwatch import AutoRestart
    app, cfg, root = env
    a, ah = _admin(env)
    status = tmp_path / 'dabmux.json'
    monkeypatch.setattr(api_mod, 'DABMUX_STATUS', str(status))
    ar = AutoRestart(app.config['WS'], cfg, str(status))
    app.config['DABMUX_RESTART'] = ar
    ar._save_result(False, 'The build failed, so odr-dabmux was not restarted')
    t = ar.result()['at']
    status.write_text(json.dumps({'state': 'error', 'updated_at': t - 1}))
    assert a.get('/api/dabmux').json['restart_result']['ok'] is False
    # the updater rebuilt it later on its own (no restart): the failure is no longer news
    status.write_text(json.dumps({'state': 'idle', 'updated_at': t + 60}))
    assert a.get('/api/dabmux').json['restart_result'] is None


def test_schedule_with_time_slots(env):
    app, cfg, root = env
    a, ah = _admin(env)
    body = {'name': 'Opt-out', 'repeat': 'weekly', 'enabled': True,
            'actions': [{'type': 'label', 'station': '2501', 'label': 'Opt Out'}],
            'slots': [{'days': [0, 1, 2, 3], 'start': '18:00', 'end': '20:00'},
                      {'days': [4], 'start': '12:00', 'end': '14:00'}, {'days': [4], 'start': '18:00', 'end': '22:00'}]}
    r = a.post('/api/schedule', json=body, headers=ah)
    assert r.status_code == 200, r.json
    ev = [e for e in a.get('/api/schedule').json['events'] if e['name'] == 'Opt-out'][0]
    assert [x['end'] for x in ev['slots']] == ['20:00', '14:00', '22:00'] and ev['next_text']
    body['slots'].append({'days': [4], 'start': '13:00', 'end': '15:00'})
    r = a.put(f"/api/schedule/{ev['id']}", json=body, headers=ah)
    assert r.status_code == 400 and 'overlap' in r.json['error']


def test_off_air_and_sharing_stations_can_be_removed(env):
    a, ah = _admin(env)
    lst = a.get('/api/stations').json
    audio = [s for s in lst['stations'] if s['kind'] == 'audio']
    off, sharer, host = audio[0]['id'], audio[1]['id'], audio[2]['id']
    before = {s['id']: s['subchannel_uid'] for s in audio[3:]}
    assert a.post(f'/api/stations/{off}/offair', headers=ah).status_code == 200
    assert a.post(f'/api/stations/{sharer}/share', json={'with': host}, headers=ah).status_code == 200
    for sid in (off, sharer):
        r = a.delete(f'/api/stations/{sid}/offair', headers=ah)
        assert r.status_code == 200, r.json
    lst = a.get('/api/stations').json
    assert not lst['offair'] and not lst['shared']
    ids = [s['id'] for s in lst['stations']]
    assert off not in ids and sharer not in ids and host in ids
    assert {s['id']: s['subchannel_uid'] for s in lst['stations'] if s['id'] in before} == before   # not renumbered
    assert a.get(f'/api/stations/{off}').status_code == 404
    assert a.delete(f'/api/stations/{host}/offair', headers=ah).status_code == 400     # on air: use the list


def test_helper_programs_and_station_removal(env):
    app, cfg, root = env
    a, ah = _admin(env)
    st = [s for s in a.get('/api/stations').json['stations'] if s['kind'] == 'audio']
    sid, other = st[0]['id'], st[1]['id']
    sup = str(root / 'supervisor' / 'odr-encoders.conf')
    body = {'name': 'ghr-dlplus-encoder', 'file': sup, 'command': 'python3 run.py', 'directory': '/home/ryan/dab/np/ghr',
            'user': 'ryan', 'station': sid, 'watch': True}
    for bad, msg in (({'name': 'bad name'}, 'Program name'), ({'directory': 'np/ghr'}, 'absolute'),
                     ({'command': 'echo 50%'}, '%%'), ({'name': st[0]['audio_program'] if st[0].get('audio_program') else 'x', 'file': 'nope'}, '')):
        r = a.post('/api/processes', json={**body, **bad}, headers=ah)
        assert r.status_code == 400 and msg in r.json['error'], r.json
    r = a.post('/api/processes', json=body, headers=ah)
    assert r.status_code == 200, r.json
    d = a.get('/api/processes').json
    row = next(x for x in d['programs'] if x['name'] == 'ghr-dlplus-encoder')
    assert row['kind'] == 'helper' and row['station'] == sid and row['watch'] and row['in_config']
    assert row['config']['directory'] == '/home/ryan/dab/np/ghr' and 'goes live with Apply' in row['description']
    assert sup in d['files'] and d['settings'] == {'enabled': True, 'nodata_secs': 60}
    assert a.post('/api/processes', json=body, headers=ah).status_code == 400          # exists already
    r = a.put('/api/processes/ghr-dlplus-encoder', json={'command': 'python3 run.py --fast', 'directory': '', 'user': 'ryan'}, headers=ah)
    assert r.status_code == 200, r.json
    row = next(x for x in a.get('/api/processes').json['programs'] if x['name'] == 'ghr-dlplus-encoder')
    assert row['config']['command'] == 'python3 run.py --fast' and row['config']['directory'] == ''
    # a second helper on another station, and one attached only (not in the mux's files)
    assert a.post('/api/processes', json={**body, 'name': 'other-helper', 'station': other}, headers=ah).status_code == 200
    assert a.put('/api/processes/elsewhere/attach', json={'station': sid, 'watch': True}, headers=ah).status_code == 200
    assert a.put('/api/processes/settings', json={'nodata_secs': 5}, headers=ah).status_code == 400
    assert a.put('/api/processes/settings', json={'enabled': False, 'nodata_secs': 0}, headers=ah).json == {'enabled': False, 'nodata_secs': 0}
    # removing the station with its helper: the helper goes from the file; the outside one is detached
    order = [s['id'] for s in st if s['id'] != sid]
    r = a.post('/api/stations/reorder', json={'order': order, 'remove': [sid], 'mode': 'keep',
                                               'remove_helpers': ['ghr-dlplus-encoder', 'other-helper']}, headers=ah)
    assert r.status_code == 200, r.json
    d = a.get('/api/processes').json
    names = {x['name']: x for x in d['programs']}
    assert 'ghr-dlplus-encoder' not in names                       # deleted
    assert names['other-helper']['station'] == other               # another station's: not touched
    assert names['elsewhere']['station'] is None and names['elsewhere']['watch']
    # delete a helper on its own
    assert a.delete('/api/processes/other-helper', headers=ah).status_code == 200
    assert 'other-helper' not in {x['name'] for x in a.get('/api/processes').json['programs']}
    assert a.delete('/api/processes/elsewhere', headers=ah).status_code == 400  # not in the files


def test_now_playing_api_folder_rename_and_backup(env):
    import base64
    import io
    import zipfile
    from odr_mux.nowplaying.engine import NowPlaying
    from odr_mux.watchdog import Watchdog
    app, cfg, root = env
    ws = app.config['WS']
    app.config['NOWPLAYING'] = n = NowPlaying(ws, cfg, realtime=False)
    app.config['WATCHDOG'] = Watchdog(ws, cfg)
    a, ah = _admin(env)
    d = a.get('/api/stations/2501/nowplaying').json
    assert d['config']['enabled'] is False and any(l['id'] == 'mrwish' and l['credit'] for l in d['layouts'])
    conf = d['config']
    conf.update(enabled=True)
    conf['source'].update(kind='mairlist', url='http://127.0.0.1:9/playlist/0/content', password='s3cret')
    conf['dls']['cycle'] = ['Call <tag42>01 234 5678</tag42>']
    r = a.put('/api/stations/2501/nowplaying', json=conf, headers=ah)
    assert r.status_code == 200 and r.json['config']['source']['password'] == '' and r.json['config']['source']['has_password']
    pv = a.post('/api/stations/2501/nowplaying/dls-preview', json={'template': '"{Title}" {Artist}'}, headers=ah).json
    assert pv['ok'] and pv['text'].startswith('"') and {t['name'] for t in pv['tags']} >= {'title', 'artist'}
    assert not a.post('/api/stations/2501/nowplaying/dls-preview', json={'template': '{artist'}, headers=ah).json['ok']
    png = io.BytesIO()
    from PIL import Image
    Image.new('RGB', (64, 64), (200, 0, 40)).save(png, 'PNG')
    assert a.put('/api/stations/2501/nowplaying/assets/logo', json={'data': base64.b64encode(png.getvalue()).decode()},
                 headers=ah).status_code == 200
    # the backup carries the settings and the logo, not the password (unless keys are asked for)
    z = zipfile.ZipFile(io.BytesIO(a.get('/api/setup-backup').data))
    assert 'state/nowplaying/2501/logo.img' in z.namelist()
    assert b's3cret' not in z.read('state/nowplaying.json')
    with_keys = zipfile.ZipFile(io.BytesIO(a.get('/api/setup-backup?keys=1').data))
    assert b's3cret' in with_keys.read('state/nowplaying.json')
    data = a.get('/api/setup-backup').data
    a.delete('/api/stations/2501/nowplaying/assets/logo', headers=ah)
    n.put('2501', None)
    info = a.post('/api/setup-backup/inspect', data=data, headers={**ah, 'Content-Type': 'application/zip'}).json
    assert info['nowplaying'] == 1
    res = a.post('/api/setup-backup/restore', json={'parts': {'nowplaying': True}}, headers=ah).json
    assert res['ok'], res
    assert n.get('2501')['enabled'] and n.get('2501')['dls']['cycle'] == conf['dls']['cycle']
    assert 'logo' in n.assets('2501')
    # folders: a P## folder can take the station's name (a staged change)
    f = a.get('/api/stations/2501/folder').json
    assert f['name'] == 'P01' and f['tagged'] and f['suggest'] == 'rte-radio-1'
    r = a.post('/api/stations/2501/folder', json={'name': 'rte-radio-1'}, headers=ah)
    assert r.status_code == 200 and r.json['name'] == 'rte-radio-1' and not r.json['tagged']
    assert a.post('/api/stations/2502/folder', json={'name': 'rte-radio-1'}, headers=ah).status_code == 400
    r = a.post('/api/folders/name-all', headers=ah).json
    assert {x['id'] for x in r['renamed']} >= {'2502', '2503'} and all('/P0' not in x['to'] for x in r['renamed'])
