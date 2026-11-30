"""Inspect a packet-mode .dat file as written by an SPI / Journaline / TPEG generator.

odr-dabmux (inputproto file, type packet) sends the file's packets unchanged, including their packet
address. A receiver only decodes the packets whose address matches FIG 0/3, i.e. the component's
`address` - so a generator writing a different address gives "Waiting for the page..." forever.
"""
from __future__ import annotations

import os
import time
from collections import Counter

PACKET_SIZES = {0: 24, 1: 48, 2: 72, 3: 96}


def _crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc ^ 0xFFFF


def parse_packets(data: bytes):
    """Yield (address, size, useful_len, first, last, crc_ok) for consecutive packets."""
    i = 0
    while i + 24 <= len(data):
        size = PACKET_SIZES[data[i] >> 6]
        if i + size > len(data):
            break
        pkt = data[i:i + size]
        first_last = (pkt[0] >> 2) & 3
        address = ((pkt[0] & 3) << 8) | pkt[1]
        useful = pkt[2] & 0x7F
        crc_ok = _crc16(pkt[:-2]) == ((pkt[-2] << 8) | pkt[-1])
        yield address, size, useful, bool(first_last & 2), bool(first_last & 1), crc_ok
        i += size


def inspect(path: str, expected_address=None, limit: int = 512 * 1024) -> dict:
    out = {'path': path, 'exists': os.path.exists(path)}
    if not out['exists']:
        out['problems'] = [f'{path} does not exist (yet). Is the generator running and writing there?']
        return out
    st = os.stat(path)
    out.update(size=st.st_size, mtime=st.st_mtime, age=time.time() - st.st_mtime)
    with open(path, 'rb') as f:
        data = f.read(limit)
    addrs, sizes = Counter(), Counter()
    total = bad = padding = groups = 0
    for address, size, useful, first, last, ok in parse_packets(data):
        total += 1
        sizes[size] += 1
        if not ok:
            bad += 1
            continue
        if address == 0 or useful == 0:
            padding += 1
            continue
        addrs[address] += 1
        if first:
            groups += 1
    out.update(packets=total, crc_errors=bad, padding=padding, data_groups=groups,
               addresses={f'0x{a:X}': n for a, n in addrs.most_common()},
               packet_sizes={str(k): v for k, v in sorted(sizes.items())})
    problems = []
    if st.st_size == 0:
        problems.append('The file is empty: the generator has not written anything yet.')
    elif total == 0 or bad > total * 0.5:
        problems.append('The file does not look like packet-mode data (most packet CRCs are wrong). '
                        'Is this the generator\'s DAB packet output, and is the subchannel type right?')
    elif not addrs:
        problems.append('The file only contains padding packets: no data.')
    exp = None
    if expected_address is not None:
        try:
            exp = int(str(expected_address), 0)
        except ValueError:
            exp = None
    if exp is not None and addrs and exp not in addrs:
        found = ', '.join(out['addresses'])
        problems.append(f'The generator writes packet address {found}, but the service is configured for '
                        f'0x{exp:X}. Receivers only decode the configured address, so set the packet address '
                        f'to {next(iter(out["addresses"]))} here (or change it in the generator).')
    if out.get('age', 0) > 3600 and st.st_size:
        problems.append(f'The file was last written {int(out["age"] // 60)} minutes ago; '
                        f'check that the generator is still running.')
    out['problems'] = problems
    out['ok'] = not problems
    return out


# ------------------------------------------------------------------ SPI content (TS 102 818 / 102 371)
def data_groups(data: bytes, address=None):
    """Reassemble MSC data groups from consecutive packets (optionally of one packet address)."""
    groups, cur = [], None
    i = 0
    while i + 24 <= len(data):
        size = PACKET_SIZES[data[i] >> 6]
        if i + size > len(data):
            break
        pkt = data[i:i + size]
        i += size
        addr = ((pkt[0] & 3) << 8) | pkt[1]
        if address is not None and addr != address:
            continue
        first, last = (pkt[0] >> 3) & 1, (pkt[0] >> 2) & 1
        useful = pkt[2] & 0x7F
        if first:
            cur = bytearray()
        if cur is not None:
            cur += pkt[3:3 + useful]
        if last and cur is not None:
            groups.append(bytes(cur))
            cur = None
    return groups


def mot_bodies(groups):
    """{transport id: body bytes} for complete MOT bodies (data group type 4)."""
    segs = {}
    for g in groups:
        try:
            ext, crcf, seg, uacc, dgtype = g[0] >> 7, (g[0] >> 6) & 1, (g[0] >> 5) & 1, (g[0] >> 4) & 1, g[0] & 15
            p = 2 + (2 if ext else 0)
            last = segno = 0
            if seg:
                last, segno = g[p] >> 7, ((g[p] & 0x7F) << 8) | g[p + 1]
                p += 2
            tid = None
            if uacc:
                ln, tidf = g[p] & 15, (g[p] >> 4) & 1
                if tidf:
                    tid = (g[p + 1] << 8) | g[p + 2]
                p += 1 + ln
            body = g[p:len(g) - (2 if crcf else 0)]
            if dgtype != 4 or tid is None:
                continue
            seglen = ((body[0] & 0x1F) << 8) | body[1]
            d = segs.setdefault(tid, {'parts': {}, 'last': None})
            d['parts'][segno] = body[2:2 + seglen]
            if last:
                d['last'] = segno
        except IndexError:
            continue
    out = {}
    for tid, d in segs.items():
        if d['last'] is not None and all(n in d['parts'] for n in range(d['last'] + 1)):
            out[tid] = b''.join(d['parts'][n] for n in range(d['last'] + 1))
    return out


def _len(d, p):
    n = d[p]
    if n == 0xFE:
        return (d[p + 1] << 8) | d[p + 2], p + 3
    if n == 0xFF:
        return (d[p + 1] << 16) | (d[p + 2] << 8) | d[p + 3], p + 4
    return n, p + 1


def _elements(d, p, end):
    while p < end:
        tag = d[p]
        n, q = _len(d, p + 1)
        yield tag, d[q:q + n]
        p = q + n


def _content_id(v: bytes):
    """Binary ContentId: rfa, EnsembleFlag, XPADFlag, SIdFlag, SCIdS(4) [ECC EId] SId(16|32) ..."""
    flags = v[0]
    p = 1
    ecc = eid = None
    if flags & 0x40:
        ecc, eid = v[1], (v[2] << 8) | v[3]
        p = 4
    if flags & 0x10:
        sid = int.from_bytes(v[p:p + 4], 'big')
    else:
        sid = (v[p] << 8) | v[p + 1]
    return {'ecc': ecc, 'eid': eid, 'sid': sid, 'scids': flags & 0x0F}


def _name(v: bytes):
    for tag, x in _elements(v, 0, len(v)):
        if tag == 0x01:
            return x.decode('utf-8', 'replace')
    return None


def spi_services(data: bytes, address=None):
    """Decode the binary Service Information object in an SPI stream.

    Returns {'ensemble': {'ecc','eid'} | None, 'services': [{'name', 'bearers': [content ids]}]} or None.
    """
    for body in mot_bodies(data_groups(data, address)).values():
        if body[:2] == b'\x1f\x8b':
            try:
                import gzip
                body = gzip.decompress(body)
            except OSError:
                continue
        if not body or body[0] != 0x03:
            continue
        try:
            n, p = _len(body, 1)
            out = {'ensemble': None, 'services': []}

            def services_in(v, depth=0):
                for tag, x in _elements(v, 0, len(v)):
                    if tag == 0x26:          # ensemble
                        for t2, y in _elements(x, 0, len(x)):
                            if t2 == 0x80 and len(y) >= 3 and out['ensemble'] is None:
                                out['ensemble'] = {'ecc': y[0], 'eid': (y[1] << 8) | y[2]}
                        services_in(x, depth + 1)
                    elif tag == 0x28:        # service
                        svc = {'name': None, 'bearers': []}
                        for t2, y in _elements(x, 0, len(x)):
                            if t2 in (0x12, 0x11, 0x10) and y and not svc['name'] or (t2 == 0x11 and y):
                                svc['name'] = _name(y) or svc['name']
                            elif t2 == 0x2D:  # bearer
                                for t3, z in _elements(y, 0, len(y)):
                                    if t3 == 0x80 and z:
                                        svc['bearers'].append(_content_id(z))
                        out['services'].append(svc)
            services_in(body[p:p + n])
            if out['services'] or out['ensemble']:
                return out
        except (IndexError, ValueError):
            continue
    return None


def spi_vs_mux(spi: dict, ensemble: dict, services: list):
    """Compare SPI bearers with what the mux broadcasts. services: [{'label','sid','ecc'}] (ints)."""
    rows, problems = [], []
    eecc, eeid = ensemble.get('ecc'), ensemble.get('id')
    if spi.get('ensemble') and eecc is not None and eeid is not None:
        se = spi['ensemble']
        if (se['ecc'], se['eid']) != (eecc, eeid):
            problems.append(f'The SPI file describes ensemble ECC {se["ecc"]:02X} / EId {se["eid"]:04X}, but the mux broadcasts '
                            f'ECC {eecc:02X} / EId {eeid:04X}: the ensemble logo won\'t be shown. Fix it in the SPI generator.')
    by_sid = {s['sid']: s for s in services if s.get('sid') is not None}
    for svc in spi.get('services', []):
        for b in svc['bearers']:
            m = by_sid.get(b['sid'])
            row = {'name': svc['name'], 'sid': f'{b["sid"]:04X}' if b['sid'] <= 0xFFFF else f'{b["sid"]:08X}',
                   'ecc': f'{b["ecc"]:02X}' if b['ecc'] is not None else None,
                   'eid': f'{b["eid"]:04X}' if b['eid'] is not None else None, 'ok': True, 'station': None}
            if m is None:
                row['ok'] = False
                problems.append(f'{svc["name"]}: the SPI file links it to SId {row["sid"]}, but no service in the mux has that SId.')
            else:
                row['station'] = m['label']
                want_ecc = m.get('ecc') if m.get('ecc') is not None else eecc
                if b['sid'] > 0xFFFF:
                    want_ecc = b['sid'] >> 24
                bad = []
                if b['ecc'] is not None and want_ecc is not None and b['ecc'] != want_ecc:
                    bad.append(f'ECC {b["ecc"]:02X} in the SPI file, {want_ecc:02X} on air')
                if b['eid'] is not None and eeid is not None and b['eid'] != eeid:
                    bad.append(f'EId {b["eid"]:04X} in the SPI file, {eeid:04X} on air')
                if bad:
                    row['ok'] = False
                    problems.append(f'{svc["name"]} (SId {row["sid"]}, "{m["label"]}"): {"; ".join(bad)}. '
                                    f'Receivers won\'t match its logos to the station.')
            rows.append(row)
    return rows, problems
