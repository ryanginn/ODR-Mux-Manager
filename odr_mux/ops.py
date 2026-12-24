"""Edit operations on a Project (ensemble, stations, encoders, feed switching, new stations).

Every function mutates the project in place and returns a list of *filesystem operations*
that Apply must perform (mkdir / write file / rename folder ...).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import List, Optional

from . import cu as cumod
from .encoders import (Args, audio_outputs, set_codec, set_input, tool_of, effective_codec, parse_tcp, is_local)
from .infofile import Node, parse_int, with_port, split_uri
from .project import Project, slug, station_key
from .secrets import unmask
from .supervisor_conf import Section, SupervisorFile


class OpError(ValueError):
    pass


# ------------------------------------------------------------------ helpers
def _set(node: Node, key: str, value, quoted: Optional[bool] = None):
    if value is None or value == '':
        node.remove(key)
    else:
        if isinstance(value, bool):
            value = 'true' if value else 'false'
        node.set(key, value, quoted=quoted)


_SERVICE_FIELDS = ['id', 'ecc', 'label', 'shortlabel', 'pty', 'pty-sd', 'language', 'country', 'radiodns',
                   'clusters', 'other-services']
_QUOTED = {'label', 'shortlabel', 'inputuri', 'radiodns'}


def update_fields(node: Node, data: dict, allowed: List[str]):
    for k, v in data.items():
        if k not in allowed:
            continue
        if isinstance(v, (dict, list)):
            continue
        _set(node, k, v, quoted=True if k in _QUOTED else None)


def set_ensemble(p: Project, data: dict):
    ens = p.sec('ensemble', create=True)
    update_fields(ens, data, ['id', 'ecc', 'label', 'shortlabel', 'local-time-offset', 'international-table',
                              'reconfig-counter', 'alarm-flag'])
    return []


def _station_or_fail(p: Project, key) -> dict:
    st = p.station(key)
    if st is None:
        raise OpError(f'unknown station {key}')
    return st


def update_station(p: Project, key, data: dict):
    """data: {service:{...}, subchannel:{...}, component:{...}, encoder:{...}, pad:{...}}"""
    st = _station_or_fail(p, key)
    fs = []
    if data.get('service') and st['service_uid']:
        svc = p.service(st['service_uid'])
        update_fields(svc, data['service'], _SERVICE_FIELDS)
        if 'announcements' in data['service']:
            set_service_announcements(svc, data['service']['announcements'])
    sc = p.subchannel(st['subchannel_uid'])
    if data.get('subchannel'):
        d = dict(data['subchannel'])
        if 'type' in d and d['type'] != sc.get('type'):
            # switching MP2 <-> DAB+ also switches the protection profile default
            _switch_subch_type(sc, d['type'])
        if 'startaddress' in d:
            set_start_address(sc, d.pop('startaddress'))
        update_fields(sc, d, ['type', 'bitrate', 'id', 'protection', 'protection-profile', 'inputproto',
                              'inputuri', 'buffer-management', 'buffer', 'prebuffering', 'tist-delay',
                              'nonblock', 'zmq-buffer', 'zmq-prebuffering'])
    if data.get('component') and st['component_uid']:
        comp = p.component(st['component_uid'])
        c = data['component']
        update_fields(comp, c, ['type', 'figtype', 'address', 'datagroup', 'label', 'shortlabel'])
        if 'user_apps' in c:
            set_user_apps(comp, c['user_apps'])
    if data.get('encoder') or data.get('pad'):
        if st['feed'] != 'local' or not st['audio_program']:
            raise OpError('this station is not fed by a local encoder')
        fs += update_encoder(p, st, data.get('encoder') or {}, data.get('pad') or {})
    # keep encoder bitrate in sync with the subchannel
    st2 = p.station(key)
    if st2 and st2['audio_program'] and data.get('subchannel', {}).get('bitrate'):
        prog = p.program(st2['audio_program'])
        a = Args.parse(prog.argv)
        a.set('bitrate', str(data['subchannel']['bitrate']))
        prog.argv = a.to_argv()
    return fs


def set_start_address(sc: Node, value):
    """Fixed CU position of a subchannel (patched odr-dabmux): a CU number, 'end', or empty for automatic."""
    v = str(value if value is not None else '').strip().lower()
    if v and v != 'end' and not (v.isdigit() and 0 <= int(v) <= 863):
        raise OpError('CU position: a CU number from 0 to 863, "end", or empty for automatic.')
    if v:
        sc.set('startaddress', v)
    else:
        sc.remove('startaddress')


def _switch_subch_type(sc: Node, new_type: str):
    br = parse_int(sc.get('bitrate'), 0)
    lvl = parse_int(sc.get('protection'), 3)
    if new_type == 'audio':
        # MP2: UEP if the level exists at this bitrate
        lv = lvl if (br, lvl) in cumod.UEP_TABLE else 3
        if (br, lv) in cumod.UEP_TABLE:
            sc.set('protection-profile', 'UEP')
            sc.set('protection', str(lv))
        else:
            sc.set('protection-profile', 'EEP_A')
    elif new_type == 'dabplus':
        if sc.get('protection-profile') == 'UEP' or sc.get('protection-profile') is None:
            sc.set('protection-profile', 'EEP_B' if br % 32 == 0 else 'EEP_A')
            if lvl > 4:
                sc.set('protection', '4')


ANNOUNCEMENT_TYPES = ['Alarm', 'Traffic', 'Travel', 'Warning', 'News', 'Weather', 'Event', 'Special',
                      'ProgrammeInfo', 'Sports', 'Finance']


def set_service_announcements(svc: Node, ann: dict):
    """ann: {"types": ["Traffic", ...], "clusters": "1,2"}  -> services.srv.announcements{Traffic true; clusters "1,2"}"""
    if not ann or (not ann.get('types') and not ann.get('clusters')):
        svc.remove('announcements')
        return
    a = svc.block('announcements')
    for t in ANNOUNCEMENT_TYPES:
        if t in (ann.get('types') or []):
            a.set(t, 'true')
        else:
            a.remove(t)
    if ann.get('clusters'):
        a.set('clusters', str(ann['clusters']), quoted=True)
    else:
        a.remove('clusters')


def set_user_apps(comp: Node, apps: List[str]):
    comp.remove('user-applications')
    if apps:
        ua = comp.block('user-applications')
        for a in apps:
            ua.append(Node('userapp', a)).quoted = True


def update_encoder(p: Project, st: dict, enc: dict, pad: dict):
    prog = p.program(st['audio_program'])
    a = Args.parse(prog.argv)
    old_input = (st['encoder'] or {}).get('input')
    if 'input_kind' in enc or 'input' in enc or 'tone' in enc:
        kind = enc.get('input_kind') or st['encoder']['input_kind'] or 'gstreamer'
        if kind == 'tone':
            val = tone_path(p, st['ptag'] or st['id'], enc.get('tone') or st['encoder'].get('tone') or {})
        else:
            val = unmask(enc.get('input', old_input), old_input)
        set_input(a, kind, val)
    if 'codec' in enc:
        set_codec(a, enc['codec'])
        sc = p.subchannel(st['subchannel_uid'])
        want = 'audio' if enc['codec'] == 'mp2' else 'dabplus'
        if sc.get('type') != want:
            _switch_subch_type(sc, want)
            sc.set('type', want)
    simple = {'bitrate': 'bitrate', 'rate': 'rate', 'channels': 'channels', 'dabmode': 'dabmode',
              'dabpsy': 'dabpsy', 'pad': 'pad', 'silence': 'silence', 'bandwidth': 'bandwidth',
              'audio_gain': 'audio-gain', 'icy_text': 'write-icy-text', 'stats': 'stats',
              'vlc_cache': 'vlc-cache', 'identifier': 'identifier'}
    for k, opt in simple.items():
        if k in enc:
            v = enc[k]
            a.set(opt, None if v in (None, '') else str(v))
    flags = {'drift_comp': 'drift-comp', 'icy_dlplus': 'write-icy-text-dl-plus'}
    for k, opt in flags.items():
        if k in enc:
            a.set(opt, bool(enc[k]))
    if 'afterburner' in enc:
        a.set('no-afterburner', not enc['afterburner'])
    if 'remote_outputs' in enc:
        # keep local outputs, replace the remote (other-mux) ones
        keep_edi = [v for v in a.get_all('edi') if is_local(parse_tcp(v)[0])]
        keep_zmq = [v for v in a.get_all('output') if is_local(parse_tcp(v)[0])]
        r_edi = [o['uri'] for o in enc['remote_outputs'] if o.get('kind') == 'edi' and o.get('uri')]
        r_zmq = [o['uri'] for o in enc['remote_outputs'] if o.get('kind') != 'edi' and o.get('uri')]
        a.set_all('edi', keep_edi + r_edi)
        a.set_all('output', keep_zmq + r_zmq)
    if 'bitrate' in enc and enc['bitrate']:
        p.subchannel(st['subchannel_uid']).set('bitrate', str(enc['bitrate']))
    prog.argv = a.to_argv()

    if pad and st['pad_program']:
        pp = p.program(st['pad_program'])
        pa = Args.parse(pp.argv)
        pmap = {'slide_dir': 'dir', 'sleep': 'sleep', 'label': 'label', 'label_ins': 'label-ins',
                'charset': 'charset', 'item_state': 'item-state', 'max_slide_size': 'max-slide-size',
                'xpad_interval': 'xpad-interval'}
        for k, opt in pmap.items():
            if k in pad:
                v = pad[k]
                pa.set(opt, None if v in (None, '') else str(v))
        for k, opt in {'raw_slides': 'raw-slides', 'erase': 'erase', 'raw_dls': 'raw-dls',
                       'remove_dls': 'remove-dls'}.items():
            if k in pad:
                pa.set(opt, bool(pad[k]))
        if 'dls_files' in pad:
            pa.set_all('dls', [x for x in pad['dls_files'] if x])
        pp.argv = pa.to_argv()
    return []


# ------------------------------------------------------------------ numbering helpers
def _num_suffix(uid):
    m = re.match(r'^(.*?)(\d+)$', uid or '')
    return (m.group(1), int(m.group(2)), len(m.group(2))) if m else (None, None, None)


def next_uid(existing: List[str], prefix: str, num: Optional[int] = None) -> str:
    nums = []
    width = 2
    for u in existing:
        pre, n, w = _num_suffix(u)
        if pre == prefix and n is not None:
            nums.append(n)
            width = max(width, w)
    if num is None:
        num = (max(nums) + 1) if nums else 1
    uid = f'{prefix}{num:0{width}d}'
    while uid in existing:
        num += 1
        uid = f'{prefix}{num:0{width}d}'
    return uid


def free_subch_id(p: Project) -> int:
    # include ids odr-dabmux assigns itself to subchannels without an `id` line (e.g. an SPI subchannel)
    used = set(p.effective_subch_ids().values())
    for i in list(range(1, 64)) + [0]:
        if i not in used:
            return i
    raise OpError('no free subchannel id (0..63 all used)')


def port_pattern(p: Project):
    """(offset) such that port == offset + Pnumber for most local stations, or None."""
    from collections import Counter
    c = Counter()
    for st in p.stations():
        if st['port'] and st['ptag']:
            c[st['port'] - int(st['ptag'][1:])] += 1
    if not c:
        return None
    off, n = c.most_common(1)[0]
    return off if n >= 2 else None


def next_ptag(p: Project) -> str:
    nums = [int(s['ptag'][1:]) for s in p.stations() if s['ptag']]
    # also count parked stations' tags and P folders listed in parked data
    for v in p.parked.values():
        if v.get('ptag'):
            nums.append(int(v['ptag'][1:]))
    n = (max(nums) + 1) if nums else 1
    return f'P{n:02d}'


def next_port(p: Project, ptag: Optional[str] = None) -> int:
    used = {p.subch_port(sc) for sc in p.subchannels()} - {None}
    off = port_pattern(p)
    if off is not None and ptag:
        cand = off + int(ptag[1:])
        if cand not in used:
            return cand
    # continue after the highest local input port (ignoring odd ones like 2492 when a 90xx block exists)
    block = [x for x in used if 9000 <= x < 10000] or sorted(used)
    cand = (max(block) + 1) if block else 9001
    while cand in used:
        cand += 1
    return cand


def mot_root(p: Project) -> Path:
    for st in p.stations():
        if st['mot_dir']:
            return Path(st['mot_dir']).parent
    return p.root / 'mot'


# ------------------------------------------------------------------ supervisor templates
def encoder_file(p: Project) -> SupervisorFile:
    best, n = None, -1
    for f in p.sups.values():
        k = sum(1 for s in f.programs() if tool_of(s.argv) in ('audioenc', 'padenc'))
        if k > n:
            best, n = f, k
    if best is None:
        path = str(p.root / 'supervisor' / 'odr-encoders.conf')
        best = SupervisorFile('', path)
        p.sups[path] = best
        p.sup_paths.append(path)
    return best


def _template_entries(p: Project, tool: str, name: str) -> dict:
    for s in p.programs():
        if tool_of(s.argv) == tool:
            out = {}
            for e in s.entries:
                if e.is_comment or e.key == 'command':
                    continue
                v = e.value
                if e.key in ('stdout_logfile', 'stderr_logfile'):
                    v = str(Path(v).with_name(name + '.log'))
                out[e.key] = v
            return out
    user = p.settings.get('encoder_user')
    d = {'autostart': 'true', 'autorestart': 'true', 'priority': '10', 'redirect_stderr': 'true',
         'stdout_logfile': f'/var/log/supervisor/{name}.log', 'stdout_logfile_maxbytes': '2097152',
         'stdout_logfile_backups': '2'}
    if user:
        d['user'] = user
        d['group'] = user
    return d


def tone_path(p: Project, key: str, t: dict) -> str:
    from . import tone
    try:
        return tone.path_for(tone.tone_dir(p.settings), key, t)
    except ValueError as e:
        raise OpError(str(e))


def _bin(p: Project, tool: str) -> str:
    for s in p.programs():
        if tool_of(s.argv) == tool:
            return s.argv[0]
    return f'/usr/local/bin/odr-{tool}'


def create_encoders(p: Project, st_label: str, ptag: str, port: int, enc: dict, pad: dict,
                    after: Optional[Section] = None):
    """Create an odr-padenc + odr-audioenc pair. Returns (audio_section, pad_section, fs_ops)."""
    base = enc.get('name') or slug(st_label)
    names = {s.program for s in p.programs()}
    n = base
    i = 2
    while f'odr-audioencoder-{n}' in names or f'odr-padencoder-{n}' in names:
        n = f'{base}{i}'
        i += 1
    mot = mot_root(p) / (pad.get('folder') or new_folder(p, st_label))
    f = encoder_file(p)
    fs = [{'op': 'mkdir', 'path': str(mot / 'slide')},
          {'op': 'touch', 'path': str(mot / 'INFO.dls')}]
    pad_sec = None
    padlen = enc.get('pad', 34 if (enc.get('bitrate') or 64) >= 64 else 17)
    if padlen:
        pa = Args('padenc', _bin(p, 'padenc'))
        pa.set('dir', pad.get('slide_dir') or str(mot / 'slide'))
        pa.set('sleep', str(pad.get('sleep') or 20))
        pa.set_all('dls', pad.get('dls_files') or [str(mot / 'INFO.dls')])
        pa.set('output', n)
        pa.set('label', str(pad.get('label', 12)))
        pa.set('label-ins', str(pad.get('label_ins', 1200)))
        pname = f'odr-padencoder-{n}'
        pad_sec = f.add_program(pname, _template_entries(p, 'padenc', pname), tag=ptag, after=after,
                                argv=pa.to_argv())
        after = pad_sec
    a = Args('audioenc', _bin(p, 'audioenc'))
    kind = enc.get('input_kind') or 'gstreamer'
    set_input(a, kind, tone_path(p, ptag, enc.get('tone') or {}) if kind == 'tone' else enc.get('input') or '')
    a.set('drift-comp', enc.get('drift_comp', True))
    a.set('silence', str(enc.get('silence', 60)))
    a.set('bitrate', str(enc.get('bitrate') or 64))
    a.set('rate', str(enc.get('rate') or (48000 if enc.get('codec') == 'mp2' else 48000)))
    a.set('channels', str(enc.get('channels') or 2))
    set_codec(a, enc.get('codec') or 'auto')
    if enc.get('codec') == 'mp2':
        if enc.get('dabmode'):
            a.set('dabmode', enc['dabmode'])
        if enc.get('dabpsy') is not None:
            a.set('dabpsy', str(enc['dabpsy']))
    if padlen:
        a.set('pad', str(padlen))
        a.set('pad-socket', n)
    if enc.get('icy_text'):
        a.set('write-icy-text', enc['icy_text'])
    a.set_all('edi', [f'tcp://127.0.0.1:{port}'])
    stats_dir = p.settings.get('stats_dir', '/var/tmp')
    a.set('stats', f'{stats_dir}/{ptag}.stats')
    aname = f'odr-audioencoder-{n}'
    entries = _template_entries(p, 'audioenc', aname)
    a_sec = f.add_program(aname, entries, tag=ptag, after=after, argv=a.to_argv())
    return a_sec, pad_sec, fs


# ------------------------------------------------------------------ add / feed
def add_station(p: Project, data: dict):
    """data: {label, shortlabel, sid, ecc?, pty?, language?, codec, bitrate, protection?, profile?,
              feed: local|external, external: {proto, port, uri}, encoder: {...}, pad: {...}}"""
    label = data.get('label') or 'New station'
    sid = data.get('sid')
    if not sid:
        raise OpError('a service id (SId) is required')
    if p.station(station_key(Node('x', None, [Node('id', sid)]), None)):
        raise OpError(f'service id {sid} is already used')
    svcs = p.sec('services', create=True)
    subs = p.sec('subchannels', create=True)
    comps = p.sec('components', create=True)
    codec = data.get('codec') or 'hev2'
    stype = 'audio' if codec == 'mp2' else 'dabplus'
    bitrate = int(data.get('bitrate') or (128 if codec == 'mp2' else 64))
    ptag = next_ptag(p)
    num = int(ptag[1:])
    suid = next_uid([s.key for s in p.services()], 'srv-', num if f'srv-{num:02d}' not in svcs.keys() else None)
    num = _num_suffix(suid)[1]
    scuid = next_uid([s.key for s in p.subchannels()], 'sub-', num)
    cuid = next_uid([c.key for c in p.components()], 'comp-', num)

    svc = Node(suid, None, [])
    svc.append(Node('id', sid))
    if data.get('ecc'):
        svc.append(Node('ecc', data['ecc']))
    lab = Node('label', label)
    lab.quoted = True
    svc.append(lab)
    sl = data.get('shortlabel') or label[:8]
    sln = Node('shortlabel', sl)
    sln.quoted = True
    svc.append(sln)
    svc.append(Node('pty', str(data.get('pty', 0))))
    if data.get('language'):
        svc.append(Node('language', data['language']))
    # insert data services last: put before first service that is not audio (e.g. srv-spi)
    svcs.append(svc, _insert_index_before_data(p, svcs))

    sc = Node(scuid, None, [])
    sc.append(Node('type', stype))
    sc.append(Node('bitrate', str(bitrate)))
    sc.append(Node('id', str(free_subch_id(p))))
    if codec == 'mp2':
        lvl = int(data.get('protection') or 3)
        if (bitrate, lvl) in cumod.UEP_TABLE:
            sc.append(Node('protection-profile', 'UEP'))
        else:
            sc.append(Node('protection-profile', data.get('profile') or 'EEP_A'))
    else:
        lvl = int(data.get('protection') or 3)
        sc.append(Node('protection-profile', data.get('profile') or ('EEP_B' if bitrate % 32 == 0 else 'EEP_A')))
    sc.append(Node('protection', str(lvl)))
    fs = []
    feed = data.get('feed', 'local')
    ext = data.get('external') or {}
    proto = ext.get('proto', 'edi')
    port = int(ext.get('port') or next_port(p, ptag))
    sc.append(Node('inputproto', proto))
    uri = ext.get('uri') or (f'tcp://0.0.0.0:{port}' if proto in ('edi',) else f'tcp://*:{port}')
    un = Node('inputuri', uri)
    un.quoted = True
    sc.append(un)
    if proto in ('edi', 'zmq'):
        for k, v in (('buffer-management', 'prebuffering'), ('buffer', '40'), ('prebuffering', '20')):
            sc.append(Node(k, v))
    subs.append(sc, _insert_index_before_data(p, subs, kind='sub'))

    comp = Node(cuid, None, [])
    comp.append(Node('service', suid))
    comp.append(Node('subchannel', scuid))
    if data.get('slideshow', True):
        set_user_apps(comp, ['slideshow'])
    comps.append(comp, _insert_index_before_data(p, comps, kind='comp'))

    if feed == 'local':
        enc = dict(data.get('encoder') or {})
        enc.setdefault('codec', codec)
        enc['bitrate'] = bitrate
        after = _last_encoder_section(p)
        _, _, f2 = create_encoders(p, label, ptag, port, enc, data.get('pad') or {}, after=after)
        fs += f2
    return {'station': station_key(svc, sc), 'fs': fs}


def _insert_index_before_data(p: Project, parent: Node, kind='svc'):
    """Index before the first data (packet) entry so audio stations stay together."""
    data_subs = {sc.key for sc in p.subchannels() if sc.get('type') in ('packet', 'enhancedpacket', 'data')}
    data_svcs = {c.get('service') for c in p.components() if c.get('subchannel') in data_subs}
    data_comps = {c.key for c in p.components() if c.get('subchannel') in data_subs}
    keys = {'svc': data_svcs, 'sub': data_subs, 'comp': data_comps}[kind]
    for i, c in enumerate(parent.children or []):
        if c.key in keys:
            return i
    return None


def _last_encoder_section(p: Project):
    last = None
    for s in p.programs():
        if tool_of(s.argv) in ('audioenc', 'padenc'):
            last = s
    return last


def set_feed(p: Project, key, feed: str, opts: dict):
    """Switch a station between a local encoder and an external feed.

    local -> external: the encoder programs are *parked* (kept in the draft, not in
    supervisor) so switching back restores them exactly. The subchannel keeps listening on
    its port unless opts gives a new proto/port.
    external -> local: restore parked programs, or create a new encoder pair from opts.
    """
    st = _station_or_fail(p, key)
    sc = p.subchannel(st['subchannel_uid'])
    fs = []
    if feed == 'external':
        if st['feed'] != 'local':
            raise OpError('station is already fed externally')
        parked = {'programs': [], 'ptag': st['ptag'], 'port': st['port']}
        # park every encoder feeding this station: when more than one odr-audioenc sends to the
        # port (an old copy, a backup), parking only the first leaves the next one matched and the
        # station still looks locally fed
        cur = st
        for _ in range(16):
            if cur is None or cur['feed'] != 'local' or not cur['audio_program']:
                break
            for name in (cur['pad_program'], cur['audio_program']):
                sec = p.program(name) if name else None
                if sec is None or sec.file is None:
                    continue
                tmp = SupervisorFile('')
                tmp.sections.append(sec)
                idx = sec.file.sections.index(sec)
                prev = sec.file.sections[idx - 1].name if idx > 0 else None
                parked['programs'].append({'file': sec.file.path, 'text': tmp.dumps(), 'name': name, 'after': prev})
                sec.file.remove_section(sec)
            cur = p.station(key)
        p.parked[st['id']] = parked
        proto = opts.get('proto') or sc.get('inputproto') or 'edi'
        port = int(opts.get('port') or st['port'] or next_port(p))
        sc.set('inputproto', proto)
        sc.set('inputuri', opts.get('uri') or (f'tcp://0.0.0.0:{port}' if proto == 'edi' else f'tcp://*:{port}'),
               quoted=True)
        return fs
    if feed == 'local':
        if st['feed'] == 'local':
            raise OpError('station is already fed locally')
        port = st['port'] or int(opts.get('port') or next_port(p))
        if sc.get('inputproto') not in ('edi', 'zmq'):
            sc.set('inputproto', 'edi')
            sc.set('inputuri', f'tcp://0.0.0.0:{port}', quoted=True)
            for k, v in (('buffer-management', 'prebuffering'), ('buffer', '40'), ('prebuffering', '20')):
                if sc.get(k) is None:
                    sc.set(k, v)
        parked = p.parked.pop(st['id'], None)
        if parked and not opts.get('fresh'):
            after = None
            for prog in parked['programs']:
                f = p.sups.get(prog['file']) or encoder_file(p)
                tmp = SupervisorFile(prog['text'])
                first = False
                if after is None or after not in f.sections:
                    if prog.get('after') is None and 'after' in prog:
                        first = True
                    else:
                        after = next((x for x in f.sections if x.name == prog.get('after')), None) \
                            or _last_encoder_section(p)
                for sec in tmp.sections:
                    sec.file = f
                    if first:
                        idx = 0
                    else:
                        idx = f.sections.index(after) + 1 if after in f.sections else len(f.sections)
                    f.sections.insert(idx, sec)
                    after = sec
            # make sure the restored encoder points at the station's port
            st2 = p.station(key)
            if st2['feed'] != 'local' and st2['port'] != parked.get('port'):
                prog = p.program(parked['programs'][-1]['name'])
                a = Args.parse(prog.argv)
                a.set_all('edi', [f'tcp://127.0.0.1:{st2["port"]}'])
                a.set_all('output', [v for v in a.get_all('output') if not is_local(parse_tcp(v)[0])])
                prog.argv = a.to_argv()
            # the bitrate may have changed while the station was fed externally: the restored
            # encoder must match the subchannel again
            br = parse_int(sc.get('bitrate'))
            for prog in (p.program(x['name']) for x in parked['programs']):
                if prog is None or tool_of(prog.argv) != 'audioenc':
                    continue
                a = Args.parse(prog.argv)
                if br and a.get('bitrate') is not None and parse_int(a.get('bitrate')) != br:
                    a.set('bitrate', str(br))
                    prog.argv = a.to_argv()
            return fs
        ptag = (parked or {}).get('ptag') or next_ptag(p)
        enc = dict(opts.get('encoder') or {})
        enc.setdefault('codec', 'mp2' if sc.get('type') == 'audio' else 'auto')
        enc['bitrate'] = parse_int(sc.get('bitrate'), 64)
        _, _, f2 = create_encoders(p, st['label'] or 'station', ptag, port, enc, opts.get('pad') or {},
                                   after=_last_encoder_section(p))
        return f2
    raise OpError(f'unknown feed {feed}')


# ---------------------------------------------------------------- off air / on air
OFFAIR = 'odr-mux-manager-offair'


def offair_stations(p: Project) -> List[dict]:
    """Stations taken off air: kept, block for block, in a section odr-dabmux ignores."""
    sec = p.sec(OFFAIR)
    out = []
    for blk in (sec.children if sec is not None and sec.children else []):
        if blk.get(SHARED) is not None:
            continue          # sharing another station's audio: its service is still on air
        svcs = blk.child('services')
        subs = blk.child('subchannels')
        svc = svcs.children[0] if svcs is not None and svcs.children else None
        sc = subs.children[0] if subs is not None and subs.children else None
        out.append({'id': blk.key, 'label': svc.get('label') if svc is not None else blk.key,
                    'type': sc.get('type') if sc is not None else None,
                    'bitrate': parse_int(sc.get('bitrate'), 0) if sc is not None else 0,
                    'cu': p.subch_cu(sc) if sc is not None else 0, 'since': blk.get('since')})
    return out


def _rerender(node: Node):
    # written again with the indentation of its new place (comments are kept)
    node.raw = None
    node.raw_close = None
    node.indent = None
    for c in node.children or []:
        _rerender(c)


def _move(node: Node, to: Node, index: Optional[int] = None):
    if node.parent is not None:
        node.parent.remove(node)
    _rerender(node)
    to.append(node, None if index is None else min(index, len(to.children or [])))


POS = 'odr-mux-manager-position'     # where a node was before it went off air
NEXT = 'odr-mux-manager-before'       # ... and the node that followed it
SHARED = 'shared-component'           # off-air block of a station that shares another's audio


def _park(moves, blk: Node):
    """Move (section, node) pairs into an off-air block, noting where each one was."""
    for where, node in moves:
        if node is not None and node.parent is not None and node.parent.children:
            sibs = node.parent.children
            i = sibs.index(node)
            node.set(POS, str(i))
            if i + 1 < len(sibs):
                node.set(NEXT, sibs[i + 1].key, quoted=True)
    for where, node in moves:
        if node is not None:
            _move(node, blk.child(where) or blk.block(where))


def _pin_subch_ids(p: Project):
    # subchannels without an id are numbered by odr-dabmux from their position: write the current
    # numbers down, so the other stations keep theirs when one leaves
    eff = p.effective_subch_ids()
    for sc in p.subchannels():
        if sc.get('id') is None and eff.get(sc.key) is not None:
            sc.set('id', str(eff[sc.key]))


def _sharers(p: Project, sc_uid: str) -> List[str]:
    """Services that share the audio of subchannel `sc_uid`."""
    sec = p.sec(OFFAIR)
    out = []
    for blk in (sec.children if sec is not None and sec.children else []):
        c = p.component(blk.get(SHARED)) if blk.get(SHARED) else None
        if c is not None and c.get('subchannel') == sc_uid:
            svc = p.service(c.get('service'))
            out.append(svc.get('label') if svc is not None and svc.get('label') else blk.key)
    return out


def shared_stations(p: Project) -> List[dict]:
    """Stations that carry another station's audio for now; their own subchannel waits off air."""
    sec = p.sec(OFFAIR)
    out = []
    for blk in (sec.children if sec is not None and sec.children else []):
        if blk.get(SHARED) is None:
            continue
        c = p.component(blk.get(SHARED))
        svc = p.service(c.get('service')) if c is not None else None
        host = p.station(c.get('subchannel')) if c is not None and c.get('subchannel') else None
        subs = blk.child('subchannels')
        sc = subs.children[0] if subs is not None and subs.children else None
        out.append({'id': blk.key, 'label': svc.get('label') if svc is not None else blk.key,
                    'with': host['id'] if host else None, 'with_label': host['label'] if host else None,
                    'type': sc.get('type') if sc is not None else None,
                    'bitrate': parse_int(sc.get('bitrate'), 0) if sc is not None else 0,
                    'cu': p.subch_cu(sc) if sc is not None else 0, 'since': blk.get('since')})
    return out


def share_audio(p: Project, key: str, host_key: str, since: str = '') -> dict:
    """Let station `key` carry `host_key`'s audio: its service stays on air, its component points at
    the host's subchannel, and its own subchannel (encoders still running) waits off air until it
    opts out again with put_on_air. The classic regional opt-out."""
    st = _station_or_fail(p, key)
    host = _station_or_fail(p, host_key)
    if st['subchannel_uid'] == host['subchannel_uid']:
        raise OpError('A station cannot share its own audio.')
    if st['kind'] != 'audio' or host['kind'] != 'audio':
        raise OpError('Only audio stations can share audio.')
    comp = p.component(st['component_uid']) if st['component_uid'] else None
    if comp is None or not st['service_uid']:
        raise OpError('This station has no service of its own.')
    sc_uid = st['subchannel_uid']
    others = [c.key for c in p.components() if c.get('subchannel') == sc_uid and c is not comp]
    if others or _sharers(p, sc_uid):
        raise OpError('Other services use this station\'s audio; it cannot share another\'s.')
    sec = p.sec(OFFAIR, create=True)
    if sec.child(st['id']) is not None:
        raise OpError('This station is already off air or sharing.')
    _pin_subch_ids(p)
    blk = sec.block(st['id'])
    if since:
        blk.set('since', since, quoted=True)
    blk.set(SHARED, comp.key, quoted=True)
    moves = [('subchannels', p.subchannel(sc_uid))]
    ens = p.sec('ensemble')
    an = ens.child('announcements') if ens is not None else None
    for cl in (an.children if an is not None and an.children else []):
        if cl.get('subchannel') == sc_uid:
            moves.append(('announcements', cl))
    _park(moves, blk)
    if an is not None and not an.children:
        ens.remove(an)
    comp.set('subchannel', host['subchannel_uid'])
    return {'id': st['id'], 'label': st['label'], 'with': host['id']}


def take_off_air(p: Project, key: str, since: str = '', pin_ids: bool = True) -> dict:
    """Remove a station from the multiplex but keep everything to put it back exactly.

    The service, its components, its subchannel, announcement clusters that use the subchannel and
    linkage sets keyed on the service move into the off-air section. Encoders keep running, so
    putting it back on is instant.
    """
    st = _station_or_fail(p, key)
    sharing = _sharers(p, st['subchannel_uid'])
    if sharing:
        raise OpError(f'{", ".join(sharing)} share{"s" if len(sharing) == 1 else ""} this station\'s audio: '
                      'give them their own audio first.')
    sec = p.sec(OFFAIR, create=True)
    if sec.child(st['id']) is not None:
        raise OpError('This station is already off air.')
    if pin_ids:
        _pin_subch_ids(p)
    blk = sec.block(st['id'])
    if since:
        blk.set('since', since, quoted=True)
    svc_uid, sc_uid = st['service_uid'], st['subchannel_uid']
    moves = []
    if svc_uid:
        moves.append(('services', p.service(svc_uid)))
    for c in p.components():
        if c.get('subchannel') == sc_uid or (svc_uid and c.get('service') == svc_uid):
            moves.append(('components', c))
    moves.append(('subchannels', p.subchannel(sc_uid)))
    ens = p.sec('ensemble')
    an = ens.child('announcements') if ens is not None else None
    for cl in (an.children if an is not None and an.children else []):
        if cl.get('subchannel') == sc_uid:
            moves.append(('announcements', cl))
    lk = p.sec('linking')
    for ls in (lk.children if lk is not None and lk.children else []):
        if svc_uid and ls.get('keyservice') == svc_uid:
            moves.append(('linking', ls))
    _park(moves, blk)
    for name in ('linking',):
        s = p.sec(name)
        if s is not None and not s.children:
            p.mux.root.remove(s)
    if an is not None and not an.children:
        ens.remove(an)
    return {'id': st['id'], 'label': st['label']}


def offair_holder(p: Project, where: str, uid: str) -> Optional[str]:
    """The off-air station that keeps node `uid` of section `where` (e.g. a component)."""
    sec = p.sec(OFFAIR)
    for blk in (sec.children if sec is not None and sec.children else []):
        part = blk.child(where)
        if part is not None and part.child(uid) is not None:
            return blk.key
    return None


def is_off_air(p: Project, key: str) -> bool:
    sec = p.sec(OFFAIR)
    return sec is not None and sec.child(key) is not None


def edit_off_air(p: Project, key: str, fn):
    """Run `fn(p)` on an off-air station as if it were on air, then put it back off air.

    The station keeps its "since" and its place in the file; no room or id checks apply, since it
    does not take part in the multiplex until it is put back on.
    """
    blk = p.sec(OFFAIR).child(key)
    since = blk.get('since') or ''
    subs = blk.child('subchannels')
    sc_uids = [sc.key for sc in (subs.children if subs is not None and subs.children else [])]
    if p.station(key) is not None:
        raise OpError(f'An on-air station also uses {key}; change that one first.')
    comp = p.component(blk.get(SHARED)) if blk.get(SHARED) else None
    host_sc = comp.get('subchannel') if comp is not None else None
    put_on_air(p, key, check=False)
    try:
        return fn(p)
    finally:
        # found again by its subchannel: the edit may have changed the SId
        st = next((s for s in p.stations() if s['subchannel_uid'] in sc_uids), None)
        if st is not None:
            if sum(1 for s in p.stations() if s['id'] == st['id']) > 1:
                raise OpError(f'Another station already uses SId {st["id"]}.')
            if host_sc and p.subchannel(host_sc) is not None:
                share_audio(p, st['subchannel_uid'], host_sc, since)
            else:
                take_off_air(p, st['subchannel_uid'], since, pin_ids=False)


def put_on_air(p: Project, key: str, check: bool = True) -> dict:
    sec = p.sec(OFFAIR)
    blk = sec.child(key) if sec is not None else None
    if blk is None:
        raise OpError('This station is not off air.')
    subs = blk.child('subchannels')
    own = [sc.key for sc in (subs.children if subs is not None and subs.children else [])]
    for sc in (subs.children if subs is not None and subs.children and check else []):
        if p.subchannel(sc.key) is not None:
            raise OpError(f'Subchannel {sc.key} exists again; rename it before putting this station back.')
        sid = parse_int(sc.get('id'))
        if sid is None or sid in set(p.effective_subch_ids().values()):
            sc.set('id', str(_free_subch_id(p)))
        need = p.subch_cu(sc)
        if p.cu_used() + need > cumod.TOTAL_CU:
            raise OpError(f'Not enough room: the station needs {need} CU, {cumod.TOTAL_CU - p.cu_used()} are free.')
    svcs = blk.child('services')
    for s in (svcs.children if svcs is not None and svcs.children and check else []):
        sid = parse_int(s.get('id'))
        if p.service(s.key) is not None or any(parse_int(o.get('id')) == sid for o in p.services()):
            raise OpError(f'Another service now uses {s.key} / SId {s.get("id")}.')
    for where in ('services', 'subchannels', 'components', 'linking', 'announcements'):
        part = blk.child(where)
        if part is None:
            continue
        if where == 'announcements':
            target = p.sec('ensemble', create=True).block('announcements')
        else:
            target = p.sec(where, create=True)
        # back where they were, so the file reads as before
        for node in sorted(part.children or [], key=lambda n: parse_int(n.get(POS), 10 ** 6)):
            pos = parse_int(node.get(POS))
            nxt = target.child(node.get(NEXT)) if node.get(NEXT) else None
            if nxt is not None and nxt in (target.children or []):
                pos = target.children.index(nxt)
            node.remove(POS)
            node.remove(NEXT)
            _move(node, target, pos)
    if blk.get(SHARED):
        # back to its own audio
        comp = p.component(blk.get(SHARED))
        if comp is not None and own:
            comp.set('subchannel', own[0])
    sec.remove(blk)
    if not sec.children:
        p.mux.root.remove(sec)
    st = p.station(key)
    return {'id': key, 'label': st['label'] if st else key}


def _free_subch_id(p: Project) -> int:
    used = set(p.effective_subch_ids().values())
    for i in range(1, 64):
        if i not in used:
            return i
    raise OpError('No free subchannel id.')


def remove_off_air(p: Project, key: str, stamp: str = '') -> dict:
    """Delete a station that is off air (or carrying another station's audio) for good: its service,
    subchannel, components, announcements, linking, encoders and slide folder, as a removal from the
    Stations list does. Other stations keep their numbers."""
    import time
    from . import renumber
    if not is_off_air(p, key):
        raise OpError('This station is not off air.')
    put_on_air(p, key, check=False)
    st = p.station(key)
    if st is None:
        raise OpError('Station not found.')
    fs: List[dict] = []
    renumber._remove_station(p, st, fs, stamp or time.strftime('%Y%m%d-%H%M%S'))
    return {'id': key, 'label': st['label'], 'fs': fs}


# ---------------------------------------------------------------- helper programs
_PROG_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.\-]{0,79}$')


def helper_programs(p: Project) -> List[dict]:
    """Programs in the mux's supervisor files that are not a station's encoder."""
    enc = set()
    for s in p.stations():
        enc.update(x for x in (s['audio_program'], s['pad_program'], s.get('dmb_program')) if x)
    dm = p.dabmux_program()
    if dm is not None:
        enc.add(dm.program)
    out = []
    for f in p.sups.values():
        for sec in f.programs():
            if sec.program in enc:
                continue
            out.append({'name': sec.program, 'file': str(f.path), 'command': sec.get('command') or '',
                        'directory': sec.get('directory') or '', 'user': sec.get('user') or '',
                        'autostart': (sec.get('autostart') or 'true').lower() != 'false'})
    return out


def save_helper(p: Project, name: str, data: dict, create: bool) -> dict:
    """Create (in `data['file']`) or change a helper program: command, directory, user, autostart."""
    from .supervisor_conf import sup_bad_percent
    name = str(name or '').strip()
    if not _PROG_NAME.match(name):
        raise OpError('Program name: letters, digits, - _ and . (up to 80).')
    command = ' '.join(str(data.get('command') or '').split('\n')).strip()
    if not command:
        raise OpError('Give the command to run.')
    if sup_bad_percent(command):
        raise OpError('A % in the command must be written %% for supervisor.')
    directory = str(data.get('directory') or '').strip()
    if directory and not directory.startswith('/'):
        raise OpError('The directory must be an absolute path (starting with /).')
    user = str(data.get('user') or '').strip()
    if user and not re.match(r'^[a-z_][a-z0-9_.\-]{0,31}$', user):
        raise OpError('Not a valid user name.')
    sec = p.program(name)
    if create:
        if sec is not None:
            raise OpError(f'A program called {name} already exists.')
        path = str(data.get('file') or '')
        f = p.sups.get(path)
        if f is None:
            raise OpError('Choose one of the mux\'s supervisor files.')
        # log next to the other programs of that file (else supervisor's usual folder)
        logdir = '/var/log/supervisor'
        for other in f.programs():
            lf = other.get('stdout_logfile') or other.get('stderr_logfile') or ''
            if lf.startswith('/') and '%(' not in lf:
                logdir = str(Path(lf).parent)
                break
        entries = {'command': command}
        if directory:
            entries['directory'] = directory
        entries.update({'autostart': 'true' if data.get('autostart', True) else 'false', 'autorestart': 'true',
                        'priority': '20', 'redirect_stderr': 'true',
                        'stdout_logfile': f'{logdir}/{name}.log',
                        'stdout_logfile_maxbytes': '2097152', 'stdout_logfile_backups': '2'})
        if user:
            entries.update(user=user, group=user)
        f.add_program(name, entries)
    else:
        if sec is None:
            raise OpError(f'{name} is not in the mux\'s supervisor files, so it cannot be edited here.')
        sec.set('command', command)
        for k, v in (('directory', directory), ('user', user)):
            if v:
                sec.set(k, v)
            elif sec.entry(k) is not None:
                sec.entries.remove(sec.entry(k))
        if 'autostart' in data:
            sec.set('autostart', 'true' if data.get('autostart') else 'false')
    return {'name': name}


def remove_programs(p: Project, names: List[str]) -> dict:
    """Delete helper programs from the mux's supervisor files; supervisor stops them on Apply."""
    enc = set()
    for s in p.stations():
        enc.update(x for x in (s['audio_program'], s['pad_program'], s.get('dmb_program')) if x)
    dm = p.dabmux_program()
    if dm is not None:
        enc.add(dm.program)
    fs = []
    for name in names:
        if name in enc:
            raise OpError(f'{name} is a station\'s encoder: remove the station instead.')
        secs = [x for x in p.programs() if x.program == name]   # a copy in another file goes too
        if not secs:
            continue                        # not in the mux's files: nothing to remove here
        for sec in secs:
            sec.file.remove_section(sec)
        fs.append({'op': 'stop_program', 'name': name})
    return {'fs': fs, 'removed': [f['name'] for f in fs]}


# ------------------------------------------------------------------ encoders that feed a station
def feeding_programs(p: Project, st: dict) -> List[str]:
    """Names of every program that feeds station `st`: the encoders it is matched with, any other
    odr-audioenc sending to its input port, and the odr-padenc programs paired with those."""
    names = {x for x in (st.get('audio_program'), st.get('pad_program'), st.get('dmb_program')) if x}
    port = st.get('port')
    socks = set()
    for sec in p.programs():
        if tool_of(sec.argv) != 'audioenc':
            continue
        a = Args.parse(sec.argv)
        if sec.program in names or (port and any(o['local'] and o['port'] == port for o in audio_outputs(a))):
            names.add(sec.program)
            if a.get('pad-socket'):
                socks.add(a.get('pad-socket'))
    for sec in p.programs():
        if tool_of(sec.argv) == 'padenc' and Args.parse(sec.argv).get('output') in socks:
            names.add(sec.program)
    return sorted(names)


def encoder_owners(p: Project) -> dict:
    """program name -> station id, for every station on air, off air or carrying another's audio."""
    q = Project.from_texts(p.root, p.mux_path, p.texts(), settings=p.settings)
    for o in offair_stations(q) + shared_stations(q):
        try:
            put_on_air(q, o['id'], check=False)
        except OpError:
            pass
    owners = {}
    stations = q.stations()
    for st in stations:          # the matched pair first, so a duplicate never takes a station's own
        for n in (st.get('audio_program'), st.get('pad_program'), st.get('dmb_program')):
            if n:
                owners.setdefault(n, st['id'])
    for st in stations:
        for n in feeding_programs(q, st):
            owners.setdefault(n, st['id'])
    return owners


def leftover_encoders(p: Project, keep=()) -> List[dict]:
    """odr-audioenc / odr-padenc programs in the mux's files that no station uses (on air or off),
    e.g. a second encoder left behind by a removed station. Encoders that only send to another mux,
    and programs in `keep` (attached by hand), are not counted."""
    owners = encoder_owners(p)
    keep = set(keep)
    audio_socks = {}
    out = []
    progs = p.programs()
    for sec in progs:
        if tool_of(sec.argv) == 'audioenc':
            a = Args.parse(sec.argv)
            audio_socks.setdefault(a.get('pad-socket'), []).append(sec.program)
    for sec in progs:
        n, t = sec.program, tool_of(sec.argv)
        if n in owners or n in keep or t not in ('audioenc', 'padenc'):
            continue
        a = Args.parse(sec.argv)
        if t == 'audioenc':
            ports = [o['port'] for o in audio_outputs(a) if o['local'] and o['port']]
            if not ports:
                continue                          # feeds another mux only
            why = f'sends to port {ports[0]}, which no station takes'
        else:
            users = audio_socks.get(a.get('output'), [])
            if any(u in owners or u in keep for u in users):
                continue
            why = f'its PAD ({a.get("output") or "?"}) goes to no station\'s encoder'
        if not any(x['name'] == n for x in out):
            out.append({'name': n, 'tool': t, 'file': str(sec.file.path), 'why': why})
    return out


# ------------------------------------------------------------------ now playing
def nowplaying_pad(p: Project, sid: str, on: bool, before: Optional[dict] = None) -> dict:
    """Point a station's odr-padenc at the manager's now-playing slide folder (``--dir <MOT>/np-slides
    --sleep 0 --erase``), or back to what it had before. Returns {'fs', 'before'}."""
    st = p.station(sid)
    if not st or not st.get('pad_program'):
        raise ValueError('This station has no odr-padenc to send slides with.')
    enc = st['encoder'] or {}
    if not enc.get('mot_dir'):
        raise ValueError('This station has no MOT folder (set a slide folder or DLS file first).')
    np_dir = str(Path(enc['mot_dir']) / 'np-slides')
    prog = p.program(st['pad_program'])
    if on:
        was = {'slide_dir': enc.get('slide_dir'), 'sleep': enc.get('sleep'), 'erase': bool(enc.get('erase'))}
        update_encoder(p, st, {}, {'slide_dir': np_dir, 'sleep': 0, 'erase': True})
        op = {'op': 'mkdir', 'path': np_dir}
        if prog is not None and prog.get('user'):
            op['owner'] = prog.get('user')
            if prog.get('group'):
                op['group'] = prog.get('group')
        return {'fs': [op], 'before': was if (enc.get('slide_dir') or '').rstrip('/') != np_dir else before}
    b = before or {}
    update_encoder(p, st, {}, {'slide_dir': b.get('slide_dir') or str(Path(enc['mot_dir']) / 'slide'),
                               'sleep': b.get('sleep') if b.get('sleep') is not None else 20,
                               'erase': bool(b.get('erase'))})
    return {'fs': [], 'before': None}


# ------------------------------------------------------------------ station folders
FOLDER_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$')
_PTAG_FOLDER = re.compile(r'^P\d+$')


def folder_name(label: str) -> str:
    """A folder name from a station name: "Radio Nova 80s" -> "radio-nova-80s"."""
    import unicodedata
    plain = unicodedata.normalize('NFKD', label or '').encode('ascii', 'ignore').decode()
    s = re.sub(r'[^a-z0-9]+', '-', plain.lower()).strip('-')[:40].strip('-')
    return s or 'station'


def used_folders(p: Project, but: Optional[str] = None) -> set:
    names = set()
    for st in p.stations():
        md = (st.get('encoder') or {}).get('mot_dir') or st.get('mot_dir')
        if md and st['id'] != but:
            names.add(Path(md).name.lower())
    return names


def new_folder(p: Project, label: str) -> str:
    """A free folder name for a new station, from its name (radio-nova, radio-nova-2, ...)."""
    base = folder_name(label)
    root = mot_root(p)
    used = used_folders(p)
    n, i = base, 2
    while n.lower() in used or (root / n).exists():
        n = f'{base}-{i}'
        i += 1
    return n


def _swap_prefix(val: str, old: str, new: str) -> str:
    """Replace the folder ``old`` with ``new`` wherever a path inside ``val`` starts with it."""
    rx = re.compile(re.escape(old.rstrip('/')) + r'(?=/|$|\s|")')
    return rx.sub(new.rstrip('/'), val)


def rename_folder(p: Project, sid: str, name: str, check_disk: bool = True) -> dict:
    """Give a station's MOT folder (slides, DLS, stream-title file) a new name in the same parent folder,
    e.g. mot/P05 -> mot/radio-nova. Rewrites every path in its odr-padenc and odr-audioenc programs.
    Returns {'fs', 'old', 'new'}."""
    st = p.station(sid)
    if not st:
        raise ValueError('No such station.')
    md = (st.get('encoder') or {}).get('mot_dir') or st.get('mot_dir')
    if not md:
        raise ValueError('This station has no MOT folder (no slide folder or DLS file).')
    name = (name or '').strip()
    if not FOLDER_RE.match(name):
        raise ValueError('Use letters, digits, dots, dashes and underscores (up to 48), starting with a letter or digit.')
    old = Path(md.rstrip('/'))
    new = old.parent / name
    if new == old:
        raise ValueError('That is already its folder name.')
    if name.lower() in used_folders(p, but=sid):
        raise ValueError(f'Another station already uses {name}.')
    if check_disk and new.exists():
        raise ValueError(f'{new} already exists.')
    changed = False
    for prog_name in (st.get('pad_program'), st.get('audio_program')):
        prog = p.program(prog_name) if prog_name else None
        if prog is None:
            continue
        argv = [_swap_prefix(x, str(old), str(new)) for x in prog.argv]
        if argv != prog.argv:
            prog.argv = argv
            changed = True
    if not changed:
        raise ValueError('None of its programs use that folder, so there is nothing to rename.')
    return {'fs': [{'op': 'move_many', 'moves': [{'from': str(old), 'to': str(new)}]}], 'old': str(old), 'new': str(new)}
