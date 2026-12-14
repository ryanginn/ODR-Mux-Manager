"""Per-station "where else is this on" editor, generating odr-dabmux's linking sections.

Instead of hand-writing linkage sets, frequency lists and other-services entries, each station says:

* FM: its PI code (defaults to the SId), its FM frequencies, and whether FM carries the same programme
* DAB: which other multiplexes it is also on (and its SId there, when that is different)

and there is one list of other DAB multiplexes (label, EId, ECC, channels).

From that the manager writes entries whose names start with ``mm-``:

* ``linking { mm-<SId> { lsn, hard, keyservice, list { fm / dab entries } } }``         FIG 0/6
* ``frequency_information { mm-fm-<SId> {...}  mm-dab-<EId> {...} }``                   FIG 0/21
* ``other-services { mm-<SId>-<SId there> { id, other_ensembles } }``                  FIG 0/24

Entries without the prefix are left alone, so hand-made linking keeps working next to this. The mux
file stays the only place this lives (so the draft, Apply, backups and rollback all cover it); the
labels of other multiplexes are kept in ``other_muxes`` in the manager state, as they are cosmetic.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional

from .infofile import Node, parse_bool, parse_int
from .project import Project, merge_json

PREFIX = 'mm-'

DAB_CHANNELS = [('5A', 174.928), ('5B', 176.64), ('5C', 178.352), ('5D', 180.064), ('6A', 181.936), ('6B', 183.648),
                ('6C', 185.36), ('6D', 187.072), ('7A', 188.928), ('7B', 190.64), ('7C', 192.352), ('7D', 194.064),
                ('8A', 195.936), ('8B', 197.648), ('8C', 199.36), ('8D', 201.072), ('9A', 202.928), ('9B', 204.64),
                ('9C', 206.352), ('9D', 208.064), ('10A', 209.936), ('10N', 210.096), ('10B', 211.648),
                ('10C', 213.36), ('10D', 215.072), ('11A', 216.928), ('11N', 217.088), ('11B', 218.64),
                ('11C', 220.352), ('11D', 222.064), ('12A', 223.936), ('12N', 224.096), ('12B', 225.648),
                ('12C', 227.36), ('12D', 229.072), ('13A', 230.784), ('13B', 232.496), ('13C', 234.208),
                ('13D', 235.776), ('13E', 237.488), ('13F', 239.2)]
CH_MHZ = {c: f for c, f in DAB_CHANNELS}
MHZ_CH = {round(f, 3): c for c, f in DAB_CHANNELS}


class LinkError(ValueError):
    pass


def _hx(v) -> Optional[int]:
    """Ids typed by people: always hex, with or without 0x."""
    if v is None:
        return None
    t = str(v).strip().lower()
    t = t[2:] if t.startswith('0x') else t
    try:
        return int(t, 16) if t else None
    except ValueError:
        return None


def _hex(v: int, width=4) -> str:
    return f'0x{v:0{width}X}'


def _sid_key(v: int) -> str:
    return f'{v:04X}' if v <= 0xFFFF else f'{v:08X}'


def _children(n: Optional[Node]) -> List[Node]:
    return list(n.children) if n is not None and n.children else []


# ---------------------------------------------------------------------- reading
def _station_keys(p: Project) -> Dict[str, dict]:
    out = {}
    for st in p.stations(include_data=False):
        sid = parse_int((st.get('service') or {}).get('id'))
        if st.get('service_uid') and sid is not None:
            out[_sid_key(sid)] = st
    return out


def _mux_entry(fi: Node) -> dict:
    chans, adjacent = [], True
    for f in _children(fi.child('frequencies')):
        try:
            mhz = round(float(f.get('frequency')), 3)
        except (TypeError, ValueError):
            continue
        chans.append(MHZ_CH.get(mhz, str(mhz)))
        adjacent = adjacent and parse_bool(f.get('adjacent'), True)
    return {'eid': _hex(parse_int(fi.get('eid'), 0)), 'channels': chans, 'adjacent': adjacent,
            'continuity': parse_bool(fi.get('continuity'), True)}


def read(p: Project) -> dict:
    """The simple view, rebuilt from the ``mm-`` entries in the mux."""
    own_eid = parse_int(p.ensemble().get('id'))
    manual = {k: [c.key for c in _children(p.sec(k)) if not c.key.startswith(PREFIX)]
              for k in ('linking', 'frequency_information', 'other-services')}
    return {'muxes': read_muxes(p), 'stations': read_stations(p), 'manual': manual, 'own_eid': _hex(own_eid or 0),
            'adoptable': adopt(p, dry_run=True)}


def read_stations(p: Project) -> Dict[str, dict]:
    own_eid = parse_int(p.ensemble().get('id'))
    lk, fis, oss = p.sec('linking'), p.sec('frequency_information'), p.sec('other-services')
    stations: Dict[str, dict] = {}
    for key, st in _station_keys(p).items():
        sid = parse_int(st['service'].get('id'))
        d = {'pi': None, 'pi_ecc': None, 'fm': [], 'same': True, 'dab': [], 'lsn': None}
        ls = lk.child(PREFIX + key) if lk is not None else None
        linked = []
        if ls is not None:
            d['lsn'] = _hex(parse_int(ls.get('lsn'), 0), 3)
            d['same'] = parse_bool(ls.get('hard'), True)
            for it in _children(ls.child('list')):
                if it.get('type') == 'fm':
                    d['pi'] = _hex(parse_int(it.get('id'), 0))
                    d['pi_ecc'] = it.get('ecc')
                elif it.get('type') == 'dab':
                    linked.append((parse_int(it.get('id')), it.get('ecc')))
        fi = fis.child(f'{PREFIX}fm-{key}') if fis is not None else None
        if fi is not None:
            d['pi'] = _hex(parse_int(fi.get('pi_code'), 0))
            d['fm'] = [x for x in str(fi.get('frequencies') or '').split() if x]
        ecc_of = {s_: e for s_, e in linked}
        covered = set()
        for oe in _children(oss):
            if not oe.key.startswith(f'{PREFIX}{key}-'):
                continue
            there = parse_int(oe.get('id'))
            covered.add(there)
            for e in str(oe.get('other_ensembles') or '').split(','):
                e = parse_int(e.strip())
                if e is None or e == own_eid:
                    continue
                d['dab'].append({'eid': _hex(e), 'sid': None if there == sid else _sid_key(there),
                                 'ecc': ecc_of.get(there)})
        for there, ecc in linked:
            if there not in covered:
                d['dab'].append({'eid': None, 'sid': _sid_key(there), 'ecc': ecc})
        stations[key] = d
    return stations


# ---------------------------------------------------------------------- writing
def _fm_freqs(values) -> List[str]:
    if isinstance(values, str):
        # "87.6, 105.2" lists with commas; "87,6" is a decimal comma
        toks = []
        for t in re.split(r'[\s;]+', values):
            toks += [t] if re.fullmatch(r'\d{2,3},\d{1,2}', t) else t.split(',')
        values = toks
    out = []
    for v in values or []:
        v = str(v).strip().replace(',', '.')
        if not v:
            continue
        try:
            f = float(v)
        except ValueError:
            raise LinkError(f'"{v}" is not a frequency in MHz.')
        if not 65.0 <= f <= 108.0:
            raise LinkError(f'{v} MHz is outside the FM band.')
        s = f'{f:.1f}' if round(f, 1) == f else f'{f:.2f}'
        if s not in out:
            out.append(s)
    return out


def _channels(values) -> List[str]:
    out = []
    for c in values or []:
        c = str(c).strip().upper()
        if c not in CH_MHZ:
            raise LinkError(f'Unknown DAB channel "{c}".')
        if c not in out:
            out.append(c)
    return out


def _section(p: Project, name: str) -> Node:
    return p.sec(name, create=True)


def _drop_empty(p: Project, name: str):
    n = p.sec(name)
    if n is not None and not n.children:
        p.mux.root.remove(n)


def _free_lsn(p: Project, keep: Optional[int]) -> int:
    used = {parse_int(ls.get('lsn')) for ls in _children(p.sec('linking'))}
    if keep and keep not in used:
        return keep
    for n in range(1, 0x1000):
        if n not in used:
            return n
    raise LinkError('No free linkage set number.')


def set_muxes(p: Project, muxes: List[dict]):
    """Replace the list of other DAB multiplexes (frequency information mm-dab-<EId>)."""
    own = parse_int(p.ensemble().get('id'))
    fi = _section(p, 'frequency_information')
    seen = set()
    for m in muxes:
        eid = _hx(m.get('eid'))
        if eid is None or not 0 < eid <= 0xFFFF:
            raise LinkError(f'EId "{m.get("eid")}" must be 0x0001..0xFFFF.')
        if eid == own:
            raise LinkError(f'{_hex(eid)} is this ensemble.')
        if eid in seen:
            raise LinkError(f'EId {_hex(eid)} is listed twice.')
        seen.add(eid)
        chans = _channels(m.get('channels'))
        if not chans:
            raise LinkError(f'Pick at least one channel for {_hex(eid)}.')
        key = f'{PREFIX}dab-{eid:04X}'
        node = fi.child(key) or fi.block(key)
        adj = bool(m.get('adjacent', True))
        merge_json(node, {'oe': True, 'range_modulation': 'dab', 'eid': _hex(eid),
                          'continuity': bool(m.get('continuity', True)),
                          'frequencies': {f'ch_{c.lower()}': {'signal_mode_1': True, 'adjacent': adj,
                                                              'frequency': f'{CH_MHZ[c]:.3f}'} for c in chans}})
    for n in _children(fi):
        if n.key.startswith(PREFIX + 'dab-') and parse_int(n.get('eid')) not in seen:
            fi.remove(n)
    # stations that pointed at a removed multiplex lose that entry
    for oe in _children(p.sec('other-services')):
        if not oe.key.startswith(PREFIX):
            continue
        ids = [e.strip() for e in str(oe.get('other_ensembles') or '').split(',') if e.strip()]
        keep = [e for e in ids if parse_int(e) in seen or parse_int(e) == own]
        if keep != ids:
            if [e for e in keep if parse_int(e) != own]:
                oe.set('other_ensembles', ','.join(keep), quoted=True)
            else:
                p.sec('other-services').remove(oe)
    _drop_empty(p, 'frequency_information')
    _drop_empty(p, 'other-services')


def _ecc(v) -> Optional[int]:
    if v in (None, ''):
        return None
    e = _hx(v)
    if e is None or not 0 < e <= 0xFF:
        raise LinkError(f'ECC "{v}" must be 0x01..0xFF.')
    return e


def set_station(p: Project, key: str, data: dict):
    """Write one station's FM / other-DAB info. ``key`` is the station key (SId hex).

    data: {pi, pi_ecc, fm: "87.6 105.2", same: bool, lsn, dab: [{eid, sid, ecc}]}
    A DAB entry needs an EId (it is on that multiplex: FIG 0/24) and/or a SId other than this
    station's (it is linked to that service: FIG 0/6).
    """
    st = _station_keys(p).get(key)
    if st is None:
        raise LinkError('Station not found.')
    uid = st['service_uid']
    sid = parse_int(st['service'].get('id'))
    own = parse_int(p.ensemble().get('id'))
    ens_ecc = parse_int(p.ensemble().get('ecc'))
    svc_ecc = parse_int(st['service'].get('ecc')) or ens_ecc
    fm = _fm_freqs(data.get('fm'))
    pi = _hx(data.get('pi')) if data.get('pi') not in (None, '') else (sid if sid <= 0xFFFF else None)
    if (fm or data.get('pi') not in (None, '')) and (pi is None or not 0 < pi <= 0xFFFF):
        raise LinkError('The PI code must be 0x0001..0xFFFF.')
    pi_ecc = _ecc(data.get('pi_ecc'))
    same = bool(data.get('same', True))
    known = {parse_int(m['eid']) for m in read_muxes(p)}
    dab = []
    for d in data.get('dab') or []:
        eid = _hx(d.get('eid')) if d.get('eid') not in (None, '') else None
        if eid is not None and eid not in known:
            raise LinkError(f'{d.get("eid")} is not in the list of other multiplexes.')
        there = _hx(d.get('sid')) if d.get('sid') not in (None, '') else sid
        if there is None or there <= 0:
            raise LinkError(f'SId "{d.get("sid")}" is not valid.')
        if eid is None and there == sid:
            continue           # nothing to say: same SId, no multiplex
        dab.append((eid, there, _ecc(d.get('ecc'))))
    has_fm = bool(fm) or data.get('pi') not in (None, '')
    # --- frequency information: FM
    fi = _section(p, 'frequency_information')
    fkey = f'{PREFIX}fm-{key}'
    if fm:
        for other in _children(fi):
            if other.key != fkey and other.get('range_modulation') == 'fm' and parse_int(other.get('pi_code')) == pi \
                    and not parse_bool(other.get('oe'), False):
                raise LinkError(f'PI {_hex(pi)} already has a frequency list ({other.key}). '
                                'Convert the existing entries first (Linking & FI page).')
        node = fi.child(fkey) or fi.block(fkey)
        merge_json(node, {'oe': False, 'range_modulation': 'fm', 'pi_code': _hex(pi), 'continuity': same,
                          'frequencies': ' '.join(fm)})
        node.child('frequencies').quoted = True
    elif fi.child(fkey) is not None:
        fi.remove(fi.child(fkey))
    _drop_empty(p, 'frequency_information')
    # --- other-services (FIG 0/24): one entry per SId the station has on other multiplexes
    os_ = _section(p, 'other-services')
    by_sid: Dict[int, List[int]] = {}
    for eid, there, _e in dab:
        if eid is not None:
            by_sid.setdefault(there, []).append(eid)
    wanted = set()
    for there, eids in sorted(by_sid.items(), key=lambda x: x[0] != sid):
        okey = f'{PREFIX}{key}-{_sid_key(there)}'
        wanted.add(okey)
        ens = ([own] if there == sid else []) + sorted(set(eids))
        node = os_.child(okey) or os_.block(okey)
        merge_json(node, {'id': _hex(there, 4 if there <= 0xFFFF else 8),
                          'other_ensembles': ','.join(_hex(e) for e in ens)})
        node.child('other_ensembles').quoted = True
    for n in _children(os_):
        if n.key.startswith(f'{PREFIX}{key}-') and n.key not in wanted:
            os_.remove(n)
    _drop_empty(p, 'other-services')
    # --- linking (FIG 0/6): FM by PI, DAB services with another SId
    raw = []
    if has_fm and pi is not None:
        raw.append(('fm', 'fm', pi, pi_ecc))
    seen = set()
    for eid, there, ecc in dab:
        if there != sid and (there, ecc) not in seen:
            seen.add((there, ecc))
            raw.append((f'dab-{_sid_key(there).lower()}' + (f'-{ecc:02x}' if ecc else ''), 'dab', there, ecc))
    # an entry with an ECC other than the service's makes the set international; then every
    # entry carries its ECC
    intl = any(e is not None and e != svc_ecc for *_x, e in raw)
    items = {}
    for name, typ, ident, ecc in raw:
        it = {'type': typ, 'id': _hex(ident, 4 if ident <= 0xFFFF else 8)}
        if intl:
            it['ecc'] = f'0x{(ecc or svc_ecc or 0):02X}'
        items[name] = it
    lk = _section(p, 'linking')
    lkey = PREFIX + key
    if items:
        old = lk.child(lkey)
        want = _hx(data.get('lsn')) if data.get('lsn') not in (None, '') else None
        cur = parse_int(old.get('lsn')) if old is not None else None
        if want is not None:
            if not 0 < want <= 0xFFF:
                raise LinkError('The linkage set number must be 0x001..0xFFF.')
            for ls in _children(lk):
                if ls.key != lkey and parse_int(ls.get('lsn')) == want:
                    raise LinkError(f'Linkage set number {_hex(want, 3)} is used by {ls.key}.')
            lsn = want
        else:
            lsn = cur or _free_lsn(p, None)
        node = old or lk.block(lkey)
        merge_json(node, {'lsn': _hex(lsn, 3), 'active': True, 'hard': same, 'international': intl,
                          'keyservice': uid, 'list': items})
    elif lk.child(lkey) is not None:
        lk.remove(lk.child(lkey))
    _drop_empty(p, 'linking')
    return read_stations(p).get(key)


def read_muxes(p: Project) -> List[dict]:
    return [_mux_entry(fi) for fi in _children(p.sec('frequency_information')) if fi.key.startswith(PREFIX + 'dab-')]


# ---------------------------------------------------------------------- converting hand-made entries
def adopt(p: Project, dry_run: bool = False) -> List[dict]:
    """Move hand-made linking entries that the simple editor can show into ``mm-`` entries.

    Returns what was (or would be) converted. Entries it cannot represent stay as they are.
    """
    stations = _station_keys(p)
    by_uid = {st['service_uid']: k for k, st in stations.items()}
    by_sid = {parse_int(st['service'].get('id')): k for k, st in stations.items()}
    own = parse_int(p.ensemble().get('id'))
    lk, fis, oss = p.sec('linking'), p.sec('frequency_information'), p.sec('other-services')
    done: List[dict] = []
    muxes = {parse_int(m['eid']): m for m in read_muxes(p)}
    # other multiplexes: DAB frequency lists of other ensembles
    for fi in _children(fis):
        if fi.key.startswith(PREFIX) or fi.get('range_modulation') != 'dab':
            continue
        eid = parse_int(fi.get('eid'))
        if eid is None or eid == own or eid in muxes:
            continue
        m = _mux_entry(fi)
        if not m['channels'] or any(c not in CH_MHZ for c in m['channels']):
            continue
        muxes[eid] = m
        done.append({'what': 'mux', 'key': fi.key, 'text': f'other multiplex {_hex(eid)} ({", ".join(m["channels"])})'})
    plans: Dict[str, dict] = {}

    def plan(key):
        if key not in plans:
            cur = read_station_only(p, key)
            plans[key] = {**cur, 'dab': list(cur['dab']), 'from': []}
        return plans[key]
    for ls in _children(lk):
        if ls.key.startswith(PREFIX):
            continue
        key = by_uid.get(ls.get('keyservice'))
        items = _children(ls.child('list'))
        fms = [i for i in items if i.get('type') == 'fm']
        if key is None or len(fms) > 1 or any(i.get('type') not in ('fm', 'dab') for i in items) \
                or (PREFIX + key) in [c.key for c in _children(lk)]:
            continue
        pl = plan(key)
        if fms and pl['pi'] and parse_int(pl['pi']) != parse_int(fms[0].get('id')):
            continue
        sid = parse_int(stations[key]['service'].get('id'))
        if fms:
            pl['pi'], pl['pi_ecc'] = fms[0].get('id'), fms[0].get('ecc')
        for i in items:
            if i.get('type') == 'dab' and parse_int(i.get('id')) != sid:
                pl['dab'].append({'eid': None, 'sid': i.get('id'), 'ecc': i.get('ecc')})
        pl['lsn'], pl['same'] = ls.get('lsn'), parse_bool(ls.get('hard'), True)
        pl['from'].append(('linking', ls.key))
    for fi in _children(fis):
        if fi.key.startswith(PREFIX) or fi.get('range_modulation') != 'fm' or parse_bool(fi.get('oe'), False):
            continue
        pi = parse_int(fi.get('pi_code'))
        key = next((k for k, pl in plans.items() if pl['pi'] and parse_int(pl['pi']) == pi), None)
        if key is None:
            key = by_sid.get(pi)
            if key is None or (plans.get(key) or {}).get('pi') not in (None, fi.get('pi_code')):
                continue
        pl = plan(key)
        if pl['fm']:
            continue
        pl['pi'] = pl['pi'] or fi.get('pi_code')
        pl['fm'] = str(fi.get('frequencies') or '').split()
        pl['same'] = parse_bool(fi.get('continuity'), True)
        pl['from'].append(('frequency_information', fi.key))
    for oe in _children(oss):
        if oe.key.startswith(PREFIX):
            continue
        there = parse_int(oe.get('id'))
        key = by_sid.get(there)
        eids = [parse_int(e.strip()) for e in str(oe.get('other_ensembles') or '').split(',') if e.strip()]
        if key is None or any(e is None for e in eids) or any(e != own and e not in muxes for e in eids):
            continue
        pl = plan(key)
        for e in eids:
            if e != own:
                pl['dab'].append({'eid': _hex(e), 'sid': None, 'ecc': None})
        pl['from'].append(('other-services', oe.key))
    for key, pl in plans.items():
        if pl['from']:
            done.append({'what': 'station', 'key': key, 'text': f'{stations[key]["label"]}: ' +
                         ', '.join(f'{s} {k}' for s, k in pl['from'])})
    if dry_run:
        return done
    # write: muxes first (stations refer to them), then drop the converted entries and write stations
    set_muxes(p, [dict(m, eid=_hex(e)) for e, m in muxes.items()])
    for d in done:
        if d['what'] == 'mux' and fis is not None and fis.child(d['key']) is not None:
            fis.remove(fis.child(d['key']))
    for key, pl in plans.items():
        for sec, k in pl['from']:
            n = p.sec(sec)
            if n is not None and n.child(k) is not None:
                n.remove(n.child(k))
        set_station(p, key, {k: v for k, v in pl.items() if k != 'from'})
    for sec in ('linking', 'frequency_information', 'other-services'):
        _drop_empty(p, sec)
    return done


def read_station_only(p: Project, key: str) -> dict:
    d = read_stations(p).get(key)
    return d or {'pi': None, 'pi_ecc': None, 'fm': [], 'same': True, 'dab': [], 'lsn': None}


def remove_station(p: Project, key: str):
    """Drop the generated entries of a station (when it is removed or its SId changes)."""
    for sec, k in (('linking', PREFIX + key), ('frequency_information', f'{PREFIX}fm-{key}')):
        n = p.sec(sec)
        if n is not None and n.child(k) is not None:
            n.remove(n.child(k))
    os_ = p.sec('other-services')
    for n in _children(os_):
        if n.key.startswith(f'{PREFIX}{key}-'):
            os_.remove(n)
    for sec in ('linking', 'frequency_information', 'other-services'):
        _drop_empty(p, sec)


def move_station(p: Project, old_key: str, new_key: str, data: Optional[dict]):
    """After a SId change: write the station's entries again under its new key."""
    if old_key == new_key or not data or not (data.get('fm') or data.get('dab')):
        return
    remove_station(p, old_key)
    set_station(p, new_key, data)
