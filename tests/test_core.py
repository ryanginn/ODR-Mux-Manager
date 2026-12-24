import glob
import gzip
import hashlib
import os
import shutil
import struct
from pathlib import Path

import pytest

from odr_mux import checker, cu, dataservices, ops, renumber
from odr_mux.encoders import Args, effective_codec, set_input, tool_of
from odr_mux.infofile import InfoDoc
from odr_mux.project import Project
from odr_mux.secrets import mask, unmask, has_secret
from odr_mux.supervisor_conf import SupervisorFile
from odr_mux.textfix import repair_mojibake, short_label_flag

FIX = Path(__file__).parent / 'fixtures'
MPBNL = FIX / 'mpbnl'
MP2 = FIX / 'mp2'


# ------------------------------------------------------------------ parsing
@pytest.mark.parametrize('path', glob.glob(str(FIX / '*/conf.mux')))
def test_mux_roundtrip_is_lossless(path):
    t = open(path).read()
    assert InfoDoc(t).dumps() == t


@pytest.mark.parametrize('path', glob.glob(str(FIX / '*/supervisor/*.conf')))
def test_supervisor_roundtrip_is_lossless(path):
    t = open(path).read()
    assert SupervisorFile(t).dumps() == t


def test_info_edit_keeps_comments():
    d = InfoDoc.load(MPBNL / 'conf.mux')
    d.find('services.srv-01').set('label', 'New Label', quoted=True)
    out = d.dumps()
    assert 'label "New Label"' in out
    assert '; Linkage Set Number, 12-bit, must be unique within the country' in out
    assert InfoDoc(out).get('services.srv-01.label') == 'New Label'


def test_args_roundtrip():
    argv = ['/usr/local/bin/odr-audioenc', '--gst-uri=http://x/y', '--silence=60', '-e', 'tcp://127.0.0.1:9001', '--dab', '--dabpsy=2']
    assert Args.parse(argv).to_argv() == argv


def test_vlc_gstreamer_switch():
    a = Args.parse(['odr-audioenc', '--gst-uri=http://a', '--bitrate=96'])
    set_input(a, 'vlc', 'http://a')
    assert a.to_argv() == ['odr-audioenc', '--vlc-uri=http://a', '--bitrate=96']


def test_codec_auto_matches_odr_audioenc():
    assert effective_codec(Args.parse(['odr-audioenc', '--bitrate=48', '--channels=2'])) == 'hev2'
    assert effective_codec(Args.parse(['odr-audioenc', '--bitrate=64', '--channels=2'])) == 'he'
    assert effective_codec(Args.parse(['odr-audioenc', '--bitrate=128', '--channels=2'])) == 'aaclc'
    assert effective_codec(Args.parse(['odr-audioenc', '--bitrate=128', '--dab'])) == 'mp2'


# ------------------------------------------------------------------ capacity
def test_cu_tables():
    assert cu.cu_for('dabplus', 128, 'EEP_B', 4) == 60
    assert cu.cu_for('dabplus', 48, 'EEP_A', 4) == 24
    assert cu.cu_for('audio', 128, 'UEP', 3) == 96
    assert cu.cu_for('audio', 256, None, 3) == 192          # audio defaults to UEP
    assert cu.cu_for('audio', 56, 'UEP', 1) == 32 * 0 + cu.cu_for('audio', 56, 'EEP_A', 1)  # no UEP-1 at 56k -> EEP fallback


def test_project_stations_and_cu():
    p = Project.load(MPBNL)
    assert p.cu_used() == 863
    sts = p.stations()
    by = {s['subchannel_uid']: s for s in sts}
    assert by['sub-02']['feed'] == 'external'            # port 2492, no local encoder
    assert by['sub-03']['ptag'] == 'P04'                 # irregular numbering kept as is
    assert by['sub-03']['audio_program'] == 'odr-audioencoder-rrr'
    assert by['sub-spi']['kind'] == 'data'
    assert [c['uid'] for c in by['sub-06']['secondary_components']] == ['comp-06-sub']


def test_checker_finds_known_problems():
    codes = {(i['code'], i.get('ref', {}).get('program')) for i in checker.check(Project.load(MPBNL))}
    assert ('log-name', 'odr-padencoder-s21punk') in codes
    assert ('log-name', 'odr-padencoder-variant') in codes
    assert ('merged-opts', 'odr-audioencoder-energy106') in codes
    assert any(c == 'link-self' for c, _ in codes)
    assert not any(i['severity'] == 'error' for i in checker.check(Project.load(MPBNL)))


def test_short_label_rule_matches_dabmux():
    assert short_label_flag('MPB Radio 1', 'MPB Rad1')[0]
    assert not short_label_flag('Plus One', 'Plus 1')[0]


def test_mojibake_repair():
    assert repair_mojibake('RaidiÃ³ RÃ­-RÃ¡') == 'Raidió Rí-Rá'
    p = Project.load(MPBNL)
    checker.apply_fix(p, 'repair-labels')
    assert p.service('srv-03').get('label') == 'Raidió Rí-Rá'


def test_secret_masking():
    u = 'https://s.example/hi.aac?skey=SECRET123'
    assert has_secret(u) and 'SECRET123' not in mask(u)
    assert unmask(mask(u), u) == u


# ------------------------------------------------------------------ edits
def test_feed_flip_roundtrip_is_exact():
    for root in (MPBNL, MP2):
        for st in Project.load(root).stations():
            if st['feed'] != 'local':
                continue
            p = Project.load(root)
            t0 = p.texts()
            ops.set_feed(p, st['id'], 'external', {})
            assert p.station(st['id'])['feed'] == 'external'
            ops.set_feed(p, st['id'], 'local', {})
            t1 = p.texts()
            assert t0['mux'] == t1['mux'] and t0['sups'] == t1['sups'], st['label']


def test_feed_external_parks_every_encoder_on_the_port_and_restores_bitrate():
    from odr_mux.supervisor_conf import SupervisorFile
    p = Project.load(MPBNL)
    st = next(s for s in p.stations() if s['feed'] == 'local')
    orig = p.program(st['audio_program'])
    # a second (old) encoder sending to the same port at another bitrate
    tmp = SupervisorFile('')
    tmp.sections.append(orig)
    a = Args.parse(orig.argv)
    a.set('bitrate', '96')
    for sec in SupervisorFile(tmp.dumps().replace(f'[program:{orig.program}]', f'[program:{orig.program}-old]')).sections:
        sec.file = orig.file
        sec.argv = a.to_argv()
        orig.file.sections.append(sec)
    ops.set_feed(p, st['id'], 'external', {})
    s2 = p.station(st['id'])
    assert s2['feed'] == 'external' and s2['encoder'] is None
    assert not any(e['code'] == 'bitrate-mismatch' for e in checker.check(p, check_fs=False))
    # the bitrate changes while external; switching back brings the encoders back at the new rate
    ops.update_station(p, st['id'], {'subchannel': {'bitrate': '160'}})
    ops.set_feed(p, st['id'], 'local', {})
    for prog in (orig.program, orig.program + '-old'):
        assert Args.parse(p.program(prog).argv).get('bitrate') == '160'
    assert not any(e['code'] == 'bitrate-mismatch' for e in checker.check(p, check_fs=False))


def test_add_mp2_station_with_psy_model():
    p = Project.load(MPBNL)
    r = ops.add_station(p, {'label': 'Test FM', 'sid': '0x24FF', 'codec': 'mp2', 'bitrate': 128,
                            'encoder': {'input': 'http://x/y.mp3', 'dabpsy': 2}})
    st = p.station(r['station'])
    assert st['type'] == 'audio' and st['protection'] == 'UEP-3' and st['cu'] == 96
    a = Args.parse(p.program(st['audio_program']).argv)
    assert a.has('dab') and a.get('dabpsy') == '2'
    assert st['ptag'] == 'P27' and st['port'] == 9027
    assert any(op['op'] == 'mkdir' for op in r['fs'])


def test_external_station_gets_no_encoders():
    p = Project.load(MPBNL)
    n = len(p.programs())
    r = ops.add_station(p, {'label': 'Remote', 'sid': '0x24FE', 'codec': 'hev2', 'bitrate': 48, 'feed': 'external',
                            'external': {'proto': 'edi', 'port': 1234}})
    assert len(p.programs()) == n
    st = p.station(r['station'])
    assert st['feed'] == 'external' and st['port'] == 1234


def test_codec_switch_changes_subchannel():
    p = Project.load(MP2)
    ops.update_station(p, '2506', {'encoder': {'codec': 'mp2', 'dabpsy': 3}})
    st = p.station('2506')
    assert st['type'] == 'audio' and st['encoder']['dabpsy'] == 3


def test_journaline_data_service():
    p = Project.load(MPBNL)
    r = dataservices.add_data_service(p, {'preset': 'journaline', 'label': 'News', 'sid': '0xE3222345',
                                          'inputuri': '/x/journaline.dat'})
    st = p.station(r['station'])
    assert st['kind'] == 'data' and st['subchannel']['inputuri'] == '/x/journaline.dat'
    assert st['component']['user-applications']['userapp'] == 'journaline'
    assert st['component']['datagroup'] == 'true'


# ------------------------------------------------------------------ renumber
def test_remove_station_closes_gap():
    p = Project.load(MP2)
    ids = [s['id'] for s in p.stations()]
    res = renumber.apply(p, ids, remove=[ids[8]], mode='renumber')  # KISS, P09
    sts = p.stations()
    assert len(sts) == 18
    kp = next(s for s in sts if s['label'] == 'KISS+')
    assert (kp['subchannel_uid'], kp['port'], kp['ptag'], kp['encoder']['stats']) == ('sub-09', 9009, 'P09', '/var/tmp/P09.stats')
    assert kp['mot_dir'].endswith('/P09')
    last = sts[-1]
    assert last['ptag'] == 'P18' and last['port'] == 9018
    moves = next(o for o in res['fs'] if o['op'] == 'move_many')['moves']
    assert moves[0] == {'from': '/home/ryan/dab/mot/P10', 'to': '/home/ryan/dab/mot/P09'}
    assert any(o['op'] == 'archive' for o in res['fs'])
    assert not [i for i in checker.check(p) if i['code'] in ('port-dup', 'subch-id-dup', 'comp-ref')]
    assert any(i['label'] == 'KISS+' for i in res['impact'])


def test_external_ports_are_pinned():
    p = Project.load(MPBNL)
    ids = [s['id'] for s in p.stations() if s['kind'] == 'audio']
    renumber.apply(p, ids, remove=[ids[0]], mode='renumber')      # remove MPB Radio 1
    ext = next(s for s in p.stations() if s['label'] == 'MPB Radio 2')
    assert ext['port'] == 2492


def test_keep_mode_only_reorders():
    p = Project.load(MP2)
    ids = [s['id'] for s in p.stations()]
    order = ids[1:] + ids[:1]
    renumber.apply(p, order)                 # default: keep numbers
    sts = p.stations()
    assert sts[0]['label'] == 'RTE 2FM' and sts[0]['subchannel_uid'] == 'sub-02'


# ------------------------------------------------------------------ apply / rollback on a real folder
def _project_copy(tmp_path, src=MP2):
    root = tmp_path / 'dab'
    shutil.copytree(src, root)
    for f in list(root.rglob('*.conf')) + [root / 'conf.mux']:
        f.write_text(f.read_text().replace('/home/ryan/dab', str(root)))
    for i in range(1, 20):
        d = root / 'mot' / f'P{i:02d}' / 'slide'
        d.mkdir(parents=True)
        (d.parent / 'INFO.dls').write_text(f'station {i}')
    return root


def test_workspace_apply_and_rollback(tmp_path):
    from odr_mux.workspace import Workspace
    root = _project_copy(tmp_path)
    cfg = {'state_dir': str(tmp_path / 'state'), 'project_root': str(root), 'mux_path': str(root / 'conf.mux'),
           'supervisor_paths': [str(root / 'supervisor' / 'odr-encoders.conf')], 'run_commands': False}
    ws = Workspace(cfg)
    before = (root / 'conf.mux').read_text()
    ids = [s['id'] for s in ws.live().stations()]
    ws.edit(lambda p: renumber.apply(p, ids, remove=[ids[8]], mode='renumber'), 'test', 'remove P09')
    assert ws.has_draft() and ws.diff()
    r = ws.apply('test')
    assert r['ok'], r
    assert (root / 'mot' / 'P09' / 'INFO.dls').read_text() == 'station 10'   # P10 moved to P09
    assert not (root / 'mot' / 'P19').exists()
    assert list((root / 'mot' / '_removed').iterdir())
    assert (root / 'conf.mux').read_text() != before
    rb = ws.rollback(r['backup'], 'test')
    assert rb['ok'], rb
    assert (root / 'conf.mux').read_text() == before
    assert (root / 'mot' / 'P09' / 'INFO.dls').read_text() == 'station 9'
    assert (root / 'mot' / 'P19' / 'INFO.dls').read_text() == 'station 19'


# ------------------------------------------------------------------ DMB + on-air
def test_dmb_outer_coder_matches_odr_dabmux():
    from odr_mux.dmb import OuterCoder
    d = (FIX / 'dmb-test.ts').read_bytes()
    d = d[:len(d) // 188 * 188]
    out = OuterCoder().feed(d)
    assert hashlib.sha256(out).hexdigest() == (FIX / 'dmb-test.expected.sha256').read_text().strip()


def _frames():
    out = {}
    with gzip.open(FIX / 'onair-frames.bin.gz', 'rb') as f:
        for _ in range(2):
            scid, n = struct.unpack('>BI', f.read(5))
            fr = []
            for _ in range(n):
                (ln,) = struct.unpack('>H', f.read(2))
                fr.append(f.read(ln))
            out[scid] = fr
    return out


def test_onair_decodes_dls_and_slides_from_real_mux_output():
    from odr_mux.onair import DabPlusExtractor, MP2Extractor
    fr = _frames()
    a, b = DabPlusExtractor(48), MP2Extractor(128)
    for x in fr[1]:
        a.frame(x)
    for x in fr[2]:
        b.frame(x)
    assert a.pad.dls.text == 'Hello from DAB+ station one'
    assert b.pad.dls.text == 'MP2 station: Raidió test'
    assert a.pad.mot.mime == 'image/jpeg' and a.pad.mot.image[:2] == b'\xff\xd8'
    assert b.pad.mot.mime == 'image/jpeg' and b.pad.mot.image[:2] == b'\xff\xd8'
    assert a.info['ps'] and a.info['sbr'] and b.info['bitrate'] == 128


def test_dmb_pacer_emits_exact_rate_and_valid_codewords():
    from odr_mux.dmb import Pacer, rs_syndromes_ok, NULL_TS
    p = Pacer(136)
    d = (FIX / 'dmb-test.ts').read_bytes()
    for i in range(0, len(d) // 188 * 188, 188):
        p.put_ts(d[i:i + 188])
    out = b''.join(p.next_frame() for _ in range(200))      # more frames than input: null stuffing
    assert len(out) == 200 * 136 * 3 and p.nulls > 0
    I, M = 12, 17
    pos = (I * M * I // 204 + 1) * 204
    good = 0
    while pos + 204 + (I - 1) * M * I < len(out):
        pkt = bytes(out[pos + i + (i % I) * M * I] for i in range(204))
        assert pkt[0] == 0x47 and rs_syndromes_ok(pkt)
        good += 1
        pos += 204
    assert good > 100


def test_default_keeps_numbers_on_removal():
    p = Project.load(MP2)
    ids = [s['id'] for s in p.stations()]
    res = renumber.apply(p, ids, remove=[ids[8]])
    kp = next(s for s in p.stations() if s['label'] == 'KISS+')
    assert (kp['subchannel_uid'], kp['port'], kp['ptag']) == ('sub-10', 9010, 'P10')
    assert not any(o['op'] == 'move_many' for o in res['fs'])
    assert any(o['op'] == 'archive' for o in res['fs'])


# ------------------------------------------------------------------ T-DMB packaging
def test_tdmb_structure():
    from odr_mux.tdmb import remux
    from odr_mux.tsinfo import inspect, is_tdmb
    src = (FIX / 'dmb-test.ts').read_bytes()
    for tv in (True, False):
        out = remux(src, tv)
        assert len(out) % 188 == 0 and all(out[i] == 0x47 for i in range(0, len(out), 188))
        info = inspect(out)
        assert is_tdmb(info), info
        types = sorted((s['stream_type'], s['es_id']) for s in info['programs'][0]['streams'])
        assert types == ([(0x12, 3), (0x12, 4), (0x13, 1), (0x13, 2)] if tv else [(0x12, 4), (0x13, 1), (0x13, 2)])


def test_tdmb_descriptors():
    from odr_mux.tdmb import descr, bifs_config, initial_od
    assert descr(0x05, b'\x00' * 200)[:3] == b'\x05\x81\x48'           # 7-bit size groups
    assert bifs_config(320, 240) == bytes.fromhex('08380a000780')       # identical to GPAC's BIFSConfig
    iod = initial_od(320, 240, True)
    assert iod[0] == 0x02 and b'\x08\x38\x0a\x00\x07\x80' in iod


@pytest.mark.skipif(shutil.which('gpac') is None or shutil.which('ffmpeg') is None, reason='needs gpac + ffmpeg')
def test_tdmb_decodes_in_gpac(tmp_path):
    import subprocess
    from odr_mux.tdmb import remux
    src = (FIX / 'dmb-test.ts').read_bytes()
    (tmp_path / 'tv.ts').write_bytes(remux(src, True))
    subprocess.run(['gpac', '-i', str(tmp_path / 'tv.ts'), '-o', str(tmp_path / 'tv.mp4')], capture_output=True, timeout=120)
    r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'stream=codec_name,width', '-of', 'csv=p=0',
                        str(tmp_path / 'tv.mp4')], capture_output=True, text=True)
    assert 'h264,320' in r.stdout and 'aac' in r.stdout
    r = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(tmp_path / 'tv.mp4'), '-f', 'null', '-'], capture_output=True, text=True)
    assert r.returncode == 0 and not r.stderr.strip()


# ------------------------------------------------------------------ DL Plus, hex values, odr-dabmux pre-check
def test_dls_with_dl_plus():
    from odr_mux.monitor import parse_dls_text
    d = parse_dls_text('##### parameters { #####\nDL_PLUS=1\nDL_PLUS_ITEM_TOGGLE=0\nDL_PLUS_ITEM_RUNNING=1\n'
                       'DL_PLUS_TAG=4 0 14\nDL_PLUS_TAG=1 18 21\n##### parameters } #####\n'
                       'Whitney Houston - Love Will Save The Day')
    assert d['text'] == 'Whitney Houston - Love Will Save The Day'
    assert (d['artist'], d['title']) == ('Whitney Houston', 'Love Will Save The Day')
    assert parse_dls_text('plain text')['dlplus'] is None


def test_checker_flags_values_dabmux_cannot_parse():
    p = Project.load(MP2)
    p.subchannel('sub-01').set('id', 'auto')
    p.component('comp-02').set('type', '')
    msgs = [i['message'] for i in checker.check(p) if i['code'] == 'bad-number']
    assert any('subchannels.sub-01.id' in m for m in msgs) and any('components.comp-02.type' in m for m in msgs)
    checker.apply_fix(p, 'drop-empty')
    assert p.component('comp-02').child('type') is None


def test_empty_strings_are_never_written():
    from odr_mux.project import merge_json
    p = Project.load(MPBNL)
    merge_json(p.sec('linking'), {'set-x': {'lsn': '0x111', 'keyservice': 'srv-01', 'list': {'a': {'type': 'fm', 'id': '0x2491', 'ecc': ''}}}},
               remove_missing=False)
    assert p.sec('linking').find('set-x.list.a').child('ecc') is None


_DABMUX = shutil.which('odr-dabmux')


@pytest.mark.skipif(_DABMUX is None, reason='needs odr-dabmux')
def test_dabmux_precheck_catches_bad_configs(tmp_path):
    from odr_mux.validate import check_with_dabmux
    good = (FIX / 'mpbnl' / 'conf.mux').read_text()
    spi = tmp_path / 'output.dat'
    spi.write_bytes(b'')
    good = good.replace('/home/ryan/dab/local-SPI-generator/output/output.dat', str(spi))
    assert check_with_dabmux(good, _DABMUX)['ok']
    bad = check_with_dabmux(good.replace('        id 1\n', '        id auto\n', 1), _DABMUX)
    assert not bad['ok'] and 'hexparse' in bad['message']


def test_precheck_sandbox_uses_its_own_fifo_and_stand_in_files(tmp_path):
    # a new DMB service's FIFO only exists after Apply, and reading the live FIFO would steal frames
    # from the running mux: the test-run gets a FIFO of its own; a missing .dat gets an empty stand-in
    import stat
    from odr_mux.validate import sandbox_config
    mux = (FIX / 'mpbnl' / 'conf.mux').read_text()
    mux = mux.replace('/home/ryan/dab/local-SPI-generator/output/output.dat', '/nonexistent/output.dat')
    mux = mux.replace('subchannels {', 'subchannels {\n    sub-dmb {\n        type dmb\n        bitrate 128\n'
                      '        protection 3\n        inputproto fifo\n        inputuri "/nonexistent/dmb/x.fifo"\n'
                      '        nonblock true\n    }', 1)
    box = tmp_path / 'box'
    box.mkdir()
    fds = []
    try:
        out = InfoDoc(sandbox_config(mux, str(box), fds))
    finally:
        for fd in fds:
            os.close(fd)
    subs = out.section('subchannels')
    fifo = subs.find('sub-dmb').get('inputuri')
    assert fifo.startswith(str(box)) and stat.S_ISFIFO(os.stat(fifo).st_mode) and len(fds) == 1
    dat = subs.find('sub-spi').get('inputuri')
    assert dat.startswith(str(box)) and os.path.getsize(dat) == 0


def test_supervisor_percent_is_escaped_and_bare_percent_flagged():
    # supervisor expands %(name)s in values, so "%3d" in an HLS URL must be written "%%3d" or
    # supervisord refuses the whole file ("%d format: a real number is required, not dict")
    from odr_mux.supervisor_conf import SupervisorFile, sup_bad_percent
    url = 'http://x.akamaized.net/a/b-audio%3d320000.norewind.m3u8'
    f = SupervisorFile('')
    sec = f.add_program('enc', {'stdout_logfile': '%(here)s/enc.log'}, argv=['/usr/local/bin/odr-audioenc', f'--gst-uri={url}'])
    text = f.dumps()
    assert '%%3d' in text and '%(here)s' in text
    again = SupervisorFile(text).sections[0]
    assert again.argv[1] == f'--gst-uri={url}'
    assert not any(sup_bad_percent(e.value) for e in again.entries if e.value)
    # an existing file with a bare % is reported, and the fix escapes it
    p = Project.load(MPBNL)
    prog = next(x for x in p.programs() if tool_of(x.argv) == 'audioenc')
    prog.set('command', prog.get('command') + f'\n --gst-uri={url}')
    issues = [i for i in checker.check(p, check_fs=False) if i['code'] == 'supervisor-percent']
    assert issues and issues[0]['severity'] == 'error'
    checker.apply_fix(p, 'escape-percent')
    assert not [i for i in checker.check(p, check_fs=False) if i['code'] == 'supervisor-percent']
    assert f'--gst-uri={url}' in prog.argv


def _spi_stream(ens, services, address=1):
    """Minimal SPI packet stream: one MOT body (data group type 4) holding a binary SI object."""
    from odr_mux.datfile import _crc16

    def el(tag, body):
        return bytes([tag, len(body)]) + body

    def name(t):
        return el(0x11, el(0x01, t.encode()))
    ens_body = el(0x80, bytes([ens[0]]) + ens[1].to_bytes(2, 'big'))
    for nm, (ecc, eid, sid) in services:
        bearer = el(0x2D, el(0x80, bytes([0x40, ecc]) + eid.to_bytes(2, 'big') + sid.to_bytes(2, 'big')))
        ens_body += el(0x28, name(nm) + bearer)
    si = bytes([0x03, 0xFE]) + (len(el(0x26, ens_body))).to_bytes(2, 'big') + el(0x26, ens_body)
    seg = bytes([0x00 | (len(si) >> 8), len(si) & 0xFF]) + si
    # data group: no ext, crc, segmented, user access; type 4; last segment 0; transport id 0x1234
    # MSC data group: CRC + segment + user access flags, type 4 | continuity | last segment 0 |
    # user access: transport id flag, length 2, transport id 0x1234
    dg = bytes([0x40 | 0x20 | 0x10 | 4, 0x00, 0x80, 0x00, 0x12, 0x12, 0x34]) + seg
    crc = _crc16(dg)
    dg += bytes([crc >> 8, crc & 0xFF])
    out, chunks = b'', [dg[i:i + 91] for i in range(0, len(dg), 91)]
    for i, ch in enumerate(chunks):
        first, last = i == 0, i == len(chunks) - 1
        hdr = bytes([(3 << 6) | (1 << 4) | (first << 3) | (last << 2) | (address >> 8), address & 0xFF, len(ch)])
        pkt = hdr + ch + bytes(96 - 2 - 3 - len(ch))
        c = _crc16(pkt)
        out += pkt + bytes([c >> 8, c & 0xFF])
    return out


def test_spi_logos_are_checked_against_the_mux():
    from odr_mux.datfile import spi_services, spi_vs_mux
    data = _spi_stream((0xE2, 0xFE0A), [('Good FM', (0xE2, 0xFE0A, 0xF505)), ('Wrong ECC', (0xF2, 0xFE0A, 0xF491)),
                                        ('Gone FM', (0xE2, 0xFE0A, 0xF999))])
    spi = spi_services(data, 1)
    assert spi['ensemble'] == {'ecc': 0xE2, 'eid': 0xFE0A}
    assert [s['name'] for s in spi['services']] == ['Good FM', 'Wrong ECC', 'Gone FM']
    rows, problems = spi_vs_mux(spi, {'ecc': 0xE2, 'id': 0xFE0A},
                                [{'label': 'Good', 'sid': 0xF505, 'ecc': None}, {'label': 'R1', 'sid': 0xF491, 'ecc': None}])
    assert [r['ok'] for r in rows] == [True, False, False]
    assert 'ECC F2 in the SPI file, E2 on air' in problems[0] and 'no service in the mux' in problems[1]
    # a service with its own ECC is compared with that, not the ensemble's
    rows, _ = spi_vs_mux(spi, {'ecc': 0xE2, 'id': 0xFE0A}, [{'label': 'R1', 'sid': 0xF491, 'ecc': 0xF2}])
    assert rows[1]['ok']


def test_auto_subchannel_id_is_taken_into_account():
    # odr-dabmux gives a subchannel without `id` the lowest free id from 1 up (never 0): with
    # stations on 1..19 the SPI subchannel (no id line in the mpbnl mux) gets 26 here, and a
    # Journaline service must not reuse it
    p = Project.load(MPBNL)
    eff = p.effective_subch_ids()
    assert eff['sub-spi'] == 17                      # ids 1..16, 18..25 are taken -> 17 is the first free
    r = dataservices.add_data_service(p, {'preset': 'journaline', 'label': 'News', 'sid': '0xE322234A',
                                          'inputuri': '/x/j.dat'})
    new = p.station(r['station'])['subchannel_uid']
    assert p.effective_subch_ids()[new] not in (17,) and not [i for i in checker.check(p) if i['code'] == 'subch-id-dup']
    # reproduce the user's broken draft and fix it
    p.subchannel(new).set('id', '17')
    assert [i for i in checker.check(p) if i['code'] == 'subch-id-dup']
    checker.apply_fix(p, 'fix-subch-ids')
    assert not [i for i in checker.check(p) if i['code'] == 'subch-id-dup']
    assert p.subchannel('sub-spi').get('id') == '17'


def test_attach_journaline_to_stations():
    p = Project.load(MPBNL)
    r = dataservices.add_data_service(p, {'preset': 'journaline', 'label': 'Nuacht', 'sid': '0xE322234A',
                                          'inputuri': '/x/j.dat'})
    key = r['station']
    dataservices.set_attached(p, key, ['srv-01', 'srv-02', 'srv-04'])
    assert sorted(dataservices.attached_services(p, key)) == ['srv-01', 'srv-02', 'srv-04']
    sub = p.station(key)['subchannel_uid']
    extra = [c for c in p.components() if c.get('subchannel') == sub and c.get('service') == 'srv-02']
    assert len(extra) == 1
    c = extra[0]
    assert (c.get('type'), c.get('address'), c.get('datagroup')) == ('5', '0x1', 'true')
    assert c.find('user-applications').get('userapp') == 'journaline'
    # placed after every primary component
    keys = [x.key for x in p.components()]
    assert keys.index(c.key) > keys.index('comp-02')
    # a copy that drifted from the data service (made before a change) is brought back in step,
    # so odr-dabmux can share one SCId between them
    c.set('address', '0x7')
    c.set('datagroup', 'false')
    dataservices.ops.set_user_apps(c, [])
    p.component(p.station(key)['component_uid']).set('type', '5')
    dataservices.set_attached(p, key, ['srv-01', 'srv-02', 'srv-04'])
    assert (c.get('type'), c.get('address'), c.get('datagroup')) == ('5', '0x1', 'true')
    assert c.find('user-applications').get('userapp') == 'journaline'
    # detach one; removing an attached station drops its component too
    dataservices.set_attached(p, key, ['srv-01', 'srv-04'])
    assert sorted(dataservices.attached_services(p, key)) == ['srv-01', 'srv-04']
    ids = [s['id'] for s in p.stations() if s['kind'] == 'audio']
    renumber.apply(p, ids, remove=[p.station('2491')['id']])                 # remove MPB Radio 1 (srv-01)
    assert dataservices.attached_services(p, key) == ['srv-04']
    assert not [i for i in checker.check(p) if i['code'] == 'comp-ref']


def _packet(address, payload=b'', first=True, last=True):
    from odr_mux.datfile import _crc16
    size = 24
    body = payload[:size - 5].ljust(size - 5, b'\x00')
    hdr = bytes([(0 << 6) | ((2 if first else 0) | (1 if last else 0)) << 2 | (address >> 8), address & 0xFF,
                 len(payload[:size - 5])])
    pkt = hdr + body
    c = _crc16(pkt)
    return pkt + bytes([c >> 8, c & 0xFF])


def test_dat_inspector_finds_address_mismatch(tmp_path):
    from odr_mux.datfile import inspect
    f = tmp_path / 'j.dat'
    f.write_bytes(b''.join(_packet(0x3E8, b'journaline data') for _ in range(10)) + _packet(0))
    r = inspect(str(f), '0x1')
    assert r['addresses'] == {'0x3E8': 10} and r['padding'] == 1 and r['crc_errors'] == 0
    assert not r['ok'] and 'configured for 0x1' in r['problems'][0]
    assert inspect(str(f), '0x3E8')['ok']
    f.write_bytes(b'not packets at all' * 50)
    assert not inspect(str(f), '0x1')['ok']


# ------------------------------------------------------------------ live changes over the remote control
class _FakeRC:
    """Speaks odr-dabmux's telnet remote control: banner, '> ' prompts, 'ok' replies."""

    def __init__(self, fail_on=None, reconfigure=None, layout=None):
        import socket
        import threading
        self.cmds, self.fail_on, self.reconfigure, self.layout = [], fail_on, reconfigure, layout
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with c:
                c.sendall(b'ODR-DabMux Remote Control CLI\n**********\n> ')
                f = c.makefile('rb')
                for line in f:
                    line = line.decode().strip()
                    if line == 'quit':
                        break
                    self.cmds.append(line)
                    if line == 'list':
                        rep = 'srv-1\n\tlabel : x\n\tpty : x\n\tptysd : x\nmux\n\treload_linking : x\n'
                        if self.reconfigure:
                            rep += '\treconfigure : x\n'
                    elif line == 'get mux reconfigure':
                        rep = self.reconfigure or 'none'
                    elif line == 'get mux layout' and self.layout is not None:
                        rep = self.layout
                    elif self.fail_on and self.fail_on in line:
                        rep = 'Parameter is not exported'
                    else:
                        rep = 'ok'
                    c.sendall(rep.encode() + b'> ')

    def close(self):
        self.sock.close()


def _live_ws(tmp_path, rc_port):
    from odr_mux.workspace import Workspace
    root = _project_copy(tmp_path)
    cfg = {'state_dir': str(tmp_path / 'state'), 'project_root': str(root), 'mux_path': str(root / 'conf.mux'),
           'supervisor_paths': [str(root / 'supervisor' / 'odr-encoders.conf')], 'run_commands': True,
           'dabmux_restart': 'none', 'dabmux_rc': str(rc_port)}
    return Workspace(cfg), root


def test_label_pty_and_linking_go_on_air_without_restart(tmp_path):
    rc = _FakeRC()
    try:
        ws, root = _live_ws(tmp_path, rc.port)
        uid = ws.live().services()[0].key

        def change(p):
            s = p.service(uid)
            s.set('label', 'New Name')
            s.set('shortlabel', 'New')
            s.set('pty', '4')
            s.set('pty-sd', 'dynamic')
            ln = p.sec('linking', create=True).block('set-a')
            ln.set('lsn', '0x123')
        ws.edit(change, 'test', 'rename')
        plan = ws.live_plan()
        assert plan['live'], plan
        r = ws.apply('test')
        assert r['ok'] and r['live'], r
        assert f'set {uid} label New Name,New' in rc.cmds
        assert f'set {uid} pty 4' in rc.cmds and f'set {uid} ptysd dynamic' in rc.cmds
        assert rc.cmds[-1] == 'set mux reload_linking 1'
        assert 'New Name' in (root / 'conf.mux').read_text()
    finally:
        rc.close()


def test_structural_changes_still_restart(tmp_path):
    rc = _FakeRC()
    try:
        ws, root = _live_ws(tmp_path, rc.port)
        sc = ws.live().subchannels()[0].key
        ws.edit(lambda p: p.subchannel(sc).set('bitrate', '48'), 'test', 'bitrate')
        plan = ws.live_plan()
        assert not plan['live'] and 'subchannels' in plan['why']
        r = ws.apply('test')
        assert not r['live'] and not [c for c in rc.cmds if c.startswith('set')]
    finally:
        rc.close()


def test_apply_how_can_be_chosen(tmp_path):
    rc = _FakeRC()
    try:
        ws, root = _live_ws(tmp_path, rc.port)
        uid = ws.live().services()[0].key
        calls = []
        ws.reload = lambda sup, mux, live=None, mode=None: calls.append((sup, mux, mode)) or [f'reload {mode}']
        # a live-able change, but a full restart was asked for: nothing goes over the remote control
        ws.edit(lambda p: p.service(uid).set('label', 'Full Restart'), 'test', 'rename')
        r = ws.apply('test', how='restart')
        assert not r['live'] and calls[-1] == (False, True, 'restart')
        assert not [c for c in rc.cmds if c.startswith('set')]
        # write only: files change, nothing is reloaded
        ws.edit(lambda p: p.service(uid).set('label', 'Files Only'), 'test', 'rename')
        n = len(calls)
        r = ws.apply('test', how='none')
        assert r['ok'] and len(calls) == n and ws.live().service(uid).get('label') == 'Files Only'
        # auto still goes live
        ws.edit(lambda p: p.service(uid).set('label', 'Live Again'), 'test', 'rename')
        r = ws.apply('test', how='auto')
        assert r['live'] and len(calls) == n
    finally:
        rc.close()


def test_failed_live_change_falls_back_to_restart(tmp_path):
    rc = _FakeRC(fail_on='pty')
    try:
        ws, root = _live_ws(tmp_path, rc.port)
        uid = ws.live().services()[0].key
        ws.edit(lambda p: p.service(uid).set('pty', '7'), 'test', 'pty')
        r = ws.apply('test')
        assert not r['live']
        assert any('restarting odr-dabmux instead' in l for l in r['log'])
        assert any('restart is disabled' in l for l in r['log'])
    finally:
        rc.close()


# ------------------------------------------------------------------ dynamic PTY
def test_dynpty_path_and_rules():
    from odr_mux.dynpty import DynPtyError, extract, map_value, validate
    data = {'now': {'genre': 'News', 'n': 12}, 'items': [{'type': 'Chart Show'}]}
    assert extract(data, 'now.genre') == 'News'
    assert extract(data, 'items[0].type') == 'Chart Show' and extract(data, 'items.0.type') == 'Chart Show'
    with pytest.raises(DynPtyError):
        extract(data, 'now.missing')
    conf = validate({'enabled': True, 'url': 'http://x/y', 'rules': [{'match': 'news', 'pty': 1}, {'match': 'chart*', 'pty': 10},
                                                                     {'match': '10-14', 'pty': 4}], 'default': 'keep'})
    assert map_value('NEWS', conf)[0] == 1
    assert map_value('Chart Show', conf)[0] == 10
    assert map_value(12, conf)[0] == 4
    assert map_value('jazz', conf)[0] is None
    assert map_value(25, {**conf, 'numbers': True})[0] == 25
    assert map_value('jazz', {**conf, 'default': 'config'})[0] == 'config'
    with pytest.raises(DynPtyError):
        validate({'enabled': True, 'url': 'file:///etc/passwd'})


def test_dynpty_poll_sets_pty_on_air(tmp_path):
    import http.server
    import json as _json
    import threading
    from odr_mux.dynpty import DynPty, validate
    body = {'show': {'genre': 'sport'}}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            b = _json.dumps(body).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b)

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    class RC(_FakeRC):
        pty = '10'

        def _run(self):  # answer 'get' with the current pty
            while True:
                try:
                    c, _ = self.sock.accept()
                except OSError:
                    return
                with c:
                    c.sendall(b'banner\n> ')
                    for line in c.makefile('rb'):
                        line = line.decode().strip()
                        if line == 'quit':
                            break
                        self.cmds.append(line)
                        if line.startswith('get'):
                            rep = self.pty
                        else:
                            if ' pty ' in line:
                                self.pty = line.split()[-1]
                            rep = 'ok'
                        c.sendall(rep.encode() + b'> ')
    rc = RC()
    try:
        ws, root = _live_ws(tmp_path, rc.port)
        st = ws.live().stations()[0]
        d = DynPty(ws, ws.cfg)
        d.put(st['id'], validate({'enabled': True, 'url': f'http://127.0.0.1:{srv.server_port}/x', 'path': 'show.genre',
                                  'rules': [{'match': 'sport', 'pty': 4}]}))
        d.tick(wait=True)
        assert d.status[st['id']]['pty'] == 4 and not d.status[st['id']]['error'], d.status
        assert f"set {st['service_uid']} pty 4" in rc.cmds
        n = len(rc.cmds)
        d.tick(now=__import__('time').time() + 999, wait=True)      # same value: only a get, no set
        assert not any(c.startswith('set') for c in rc.cmds[n:])
    finally:
        rc.close()
        srv.shutdown()


# ------------------------------------------------------------------ simple linking
def test_simple_linking_generates_and_adopts():
    from odr_mux import linkage
    p = Project.load(MPBNL, MPBNL / 'conf.mux', [])
    r = linkage.read(p)
    assert {a['key'] for a in r['adoptable']} >= {'fi-dab-cfcb', '2491', '2492'}
    linkage.adopt(p)
    r = linkage.read(p)
    assert not any(r['manual'].values()) and not r['adoptable']
    assert r['muxes'][0]['eid'] == '0xCFCB' and r['muxes'][0]['channels'] == ['5A']
    s1 = r['stations']['2491']
    assert s1['lsn'] == '0x491' and s1['fm'][:2] == ['98.2', '97.4']
    assert s1['dab'] == [{'eid': None, 'sid': 'C249', 'ecc': '0xE1'}]
    # tick the other multiplex for station 2492, with its own SId there
    linkage.set_station(p, '2492', {'fm': '94.6, 94.9', 'dab': [{'eid': '0xCFCB'}, {'eid': '0xCFCB', 'sid': '0xC250'}]})
    s2 = linkage.read(p)['stations']['2492']
    assert sorted((d['eid'], d['sid'] or '') for d in s2['dab']) == [('0xCFCB', ''), ('0xCFCB', 'C250')]
    os_ = p.sec('other-services')
    assert os_.child('mm-2492-2492').get('other_ensembles') == '0x2EA1,0xCFCB'   # own EId first: we carry it too
    assert p.sec('linking').child('mm-2492').find('list.dab-c250').get('id') == '0xC250'
    with pytest.raises(linkage.LinkError):
        linkage.set_station(p, '2492', {'fm': '120.5'})
    with pytest.raises(linkage.LinkError):
        linkage.set_station(p, '2492', {'dab': [{'eid': '0x9999'}]})
    # removing the multiplex drops it from the stations
    linkage.set_muxes(p, [])
    assert linkage.read(p)['stations']['2492']['dab'] == [{'eid': None, 'sid': 'C250', 'ecc': None}]
    # SId change keeps the station's entries
    links = linkage.read_stations(p)['2492']
    p.service('srv-02').set('id', '0x2500')
    linkage.move_station(p, '2492', '2500', links)
    assert p.sec('linking').child('mm-2500') and not p.sec('linking').child('mm-2492')
    assert p.sec('frequency_information').child('mm-fm-2500').get('pi_code') == '0x2492'
    if _DABMUX:
        from odr_mux.validate import check_with_dabmux
        v = check_with_dabmux(p.mux.dumps(), _DABMUX)
        assert v['ok'], v



def test_patched_mux_takes_structural_changes_live(tmp_path):
    rc = _FakeRC(reconfigure='ok')
    try:
        ws, root = _live_ws(tmp_path, rc.port)
        sc = ws.live().subchannels()[0].key
        ws.edit(lambda p: p.subchannel(sc).set('bitrate', '48'), 'test', 'bitrate')
        plan = ws.live_plan()
        assert plan['live'] and plan['mode'] == 'reconfigure', plan
        r = ws.apply('test')
        assert r['ok'] and r['live'], r
        assert 'set mux reconfigure 1' in rc.cmds
        # outputs / general still need a restart
        ws.edit(lambda p: p.sec('general').set('tist', 'true'), 'test', 'tist')
        plan = ws.live_plan()
        assert not plan['live'] and 'general' in plan['why']
    finally:
        rc.close()


def test_rejected_reconfiguration_restarts(tmp_path):
    rc = _FakeRC(reconfigure='rejected: total size 900 CU exceeds 864')
    try:
        ws, root = _live_ws(tmp_path, rc.port)
        sc = ws.live().subchannels()[0].key
        ws.edit(lambda p: p.subchannel(sc).set('bitrate', '48'), 'test', 'bitrate')
        r = ws.apply('test')
        assert not r['live'] and any('restarting it instead' in l for l in r['log']), r['log']
    finally:
        rc.close()


def test_station_off_air_and_back_keeps_everything():
    from odr_mux import linkage
    p = Project.load(MPBNL, MPBNL / 'conf.mux', [])
    before_ids = p.effective_subch_ids()
    n, cu = len(p.stations()), p.cu_used()
    linkage.adopt(p)
    ops.take_off_air(p, '2491', 'today')
    assert len(p.stations()) == n - 1 and p.cu_used() < cu
    assert [s['id'] for s in ops.offair_stations(p)] == ['2491']
    assert p.sec('linking').child('mm-2491') is None                # its linkage set went with it
    after = p.effective_subch_ids()
    assert all(after[k] == v for k, v in before_ids.items() if k in after)   # nobody else renumbered
    with pytest.raises(ops.OpError):
        ops.take_off_air(p, '2491')
    ops.put_on_air(p, '2491')
    assert len(p.stations()) == n and p.cu_used() == cu and not ops.offair_stations(p)
    assert p.effective_subch_ids()['sub-01'] == before_ids['sub-01']
    assert p.sec('linking').child('mm-2491') is not None
    assert p.sec(ops.OFFAIR) is None
    # two off air, back in either order: everything is where it was
    order = lambda q: [[n.key for n in q.sec(x).children] for x in ('services', 'subchannels', 'components')]
    ref = order(p)
    for first, second in (('2491', '2495'), ('2495', '2491')):
        ops.take_off_air(p, '2491')
        ops.take_off_air(p, '2495')
        ops.put_on_air(p, first)
        ops.put_on_air(p, second)
        assert order(p) == ref
    assert ops.POS not in p.mux.dumps()
    if _DABMUX:
        from odr_mux.validate import check_with_dabmux
        assert check_with_dabmux(p.mux.dumps(), _DABMUX)['ok']
    # editing a station while it is off air: a no-op edit leaves the file as it was
    ops.take_off_air(p, '2495', 'yesterday')
    text = p.mux.dumps()
    ops.edit_off_air(p, '2495', lambda q: None)
    assert p.mux.dumps() == text
    ops.edit_off_air(p, '2495', lambda q: q.service(q.station('2495')['service_uid']).set('label', 'Edited', quoted=True))
    assert p.station('2495') is None and ops.offair_stations(p)[0]['label'] == 'Edited'
    assert ops.offair_stations(p)[0]['since'] == 'yesterday'
    ops.put_on_air(p, '2495')
    assert order(p) == ref and p.station('2495')['label'] == 'Edited'


def test_scheduler_rename_window_and_regional_split(tmp_path):
    from datetime import datetime
    from odr_mux import scheduler as sm
    rc = _FakeRC()
    try:
        ws, root = _live_ws(tmp_path, rc.port)
        sts = [s for s in ws.live().stations() if s['kind'] != 'data']
        a, b = sts[0], sts[1]
        sch = sm.Scheduler(ws, ws.cfg)
        with pytest.raises(sm.ScheduleError):
            sch.create({'name': 'x', 'repeat': 'weekly', 'days': [], 'start': '10:00', 'actions': []})
        ev = sch.create({'name': 'Evening name', 'repeat': 'weekly', 'days': [0, 1, 2, 3, 4], 'start': '18:00',
                         'end': '20:00', 'actions': [{'type': 'label', 'station': a['id'], 'label': 'Evening Show'},
                                                     {'type': 'pty', 'station': a['id'], 'pty': 7}]},
                         now=datetime(2026, 12, 14, 12, 0))
        # a user's unapplied change must be left alone, and must not undo the scheduled one
        ws.edit(lambda p: p.service(b['service_uid']).set('label', 'Draft Label'), 'u', 'draft')
        mon = datetime(2026, 12, 14, 17, 59)          # a Monday
        sch.tick(mon)
        assert ws.live().station(a['id'])['label'] == a['label']
        sch.tick(datetime(2026, 12, 14, 18, 0, 30))
        live = ws.live()
        assert live.station(a['id'])['label'] == 'Evening Show'
        assert live.service(a['service_uid']).get('pty') == '7'
        assert live.station(b['id'])['label'] == b['label']            # draft not applied early
        assert ws.has_draft()
        d = ws.draft()
        assert d.station(b['id'])['label'] == 'Draft Label' and d.station(a['id'])['label'] == 'Evening Show'
        assert f'set {a["service_uid"]} label Evening Show,Evening ' in rc.cmds or \
            any(c.startswith(f'set {a["service_uid"]} label Evening Show') for c in rc.cmds)
        ov = sch.overview(datetime(2026, 12, 14, 19, 0))
        assert ov['events'][0]['active']
        sch.tick(datetime(2026, 12, 14, 19, 0))                       # still inside: nothing
        sch.tick(datetime(2026, 12, 14, 20, 0, 5))
        live = ws.live()
        assert live.station(a['id'])['label'] == a['label']
        assert live.service(a['service_uid']).get('pty') == (a['service'] or {}).get('pty')
        assert ws.draft().station(a['id'])['label'] == a['label']      # draft follows the revert
        assert not sch.overview()['events'][0]['active']
        sch.tick(datetime(2026, 12, 14, 20, 30))                      # same day: does not run again
        assert not [h for h in sch.overview()['history'] if h['phase'] == 'missed']
        assert ws.live().station(a['id'])['label'] == a['label']
        # a start the manager slept through without an end window is marked missed, not run late
        ev2 = sch.create({'name': 'once', 'repeat': 'once', 'date': '2026-12-15', 'start': '09:00',
                          'actions': [{'type': 'label', 'station': a['id'], 'label': 'Late'}]},
                         now=datetime(2026, 12, 14, 21, 0))
        sch.tick(datetime(2026, 12, 15, 11, 0))
        assert ws.live().station(a['id'])['label'] == a['label']
        assert sch.overview()['history'][0]['phase'] == 'missed'
        ws.discard()

        # regional split: B goes off air (prepared), then at the split time A drops its bitrate and
        # B comes back on air; at the end it is put back as it was
        def prep(p):
            for k in (b['id'], '2509', '2503'):         # the fixture mux is over-full: make room
                ops.take_off_air(p, k, 'prep')
        ws.edit(prep, 'u', 'prep')
        ws.apply('u')
        cu_before = ws.live().cu_used()
        split = sch.create({'name': 'Regional', 'repeat': 'once', 'date': '2026-12-16', 'start': '07:00',
                            'end': '09:00', 'actions': [{'type': 'bitrate', 'station': a['id'], 'bitrate': 96},
                                                        {'type': 'onair', 'station': b['id']}]},
                            now=datetime(2026, 12, 15, 12, 0))
        sch.tick(datetime(2026, 12, 16, 7, 1))
        live = ws.live()
        assert live.station(b['id']), sch.overview()['history'][0]['message']
        assert live.station(a['id'])['bitrate'] == 96
        sch.tick(datetime(2026, 12, 16, 9, 0))
        live = ws.live()
        assert live.station(b['id']) is None and b['id'] in [o['id'] for o in ops.offair_stations(live)], sch.overview()['history'][:1]
        assert live.station(a['id'])['bitrate'] == 128
        assert live.cu_used() == cu_before
        # deleting a running event puts things back first
        sch.start_now(split['id'], now=datetime(2026, 12, 16, 8, 0))
        assert sch.overview()['events'][0]['active']
        assert ws.live().station(b['id'])
        assert sch.delete(split['id'])['ok']
        assert ws.live().station(b['id']) is None and sch.event(split['id']) is None
        # a change the checks refuse is not written
        sch.precheck = lambda p: 'refused for the test'
        ev3 = sch.create({'name': 'bad', 'repeat': 'once', 'date': '2026-12-17', 'start': '10:00',
                          'actions': [{'type': 'label', 'station': a['id'], 'label': 'Nope'}]},
                         now=datetime(2026, 12, 15, 12, 0))
        r = sch.start_now(ev3['id'])
        assert not r['ok'] and ws.live().station(a['id'])['label'] == a['label']
    finally:
        rc.close()


_SMALL_MUX = """general {
    dabmode 1
}
remotecontrol {
    telnetport %d
}
ensemble {
    id 0x4fff
    ecc 0xe2
    label "Test"
}
services {
    srv-a {
        id 0xc001
        label "A"
    }
    srv-b {
        id 0xc002
        label "B"
    }
    srv-spi {
        id 0xe2c00003
        label "SPI"
    }
}
subchannels {
    sub-a {
        type dabplus
        bitrate 64
        id 1
        protection-profile EEP_A
        protection 3
        inputproto zmq
        inputuri "tcp://*:19001"
        zmq-buffer 40
        zmq-prebuffering 20
    }
    sub-b {
        type dabplus
        bitrate 96
        id 2
        protection-profile EEP_A
        protection 3
        inputproto zmq
        inputuri "tcp://*:19002"
        zmq-buffer 40
        zmq-prebuffering 20
    }
    sub-spi {
        type packet
        bitrate 16
        id 3
        protection-profile EEP_A
        protection 3
        inputproto file
        inputuri "/tmp/spi.dat"
        startaddress end
    }
}
components {
    comp-a {
        service srv-a
        subchannel sub-a
    }
    comp-b {
        service srv-b
        subchannel sub-b
    }
    comp-spi {
        service srv-spi
        subchannel sub-spi
        type 5
    }
}
outputs {
    file "file:///dev/null?type=raw"
}
"""


def _small(tmp_path, port=0):
    d = tmp_path / 'small'
    d.mkdir(exist_ok=True)
    (d / 'conf.mux').write_text(_SMALL_MUX % port)
    return Project.load(d, d / 'conf.mux', []), d


def test_cu_layout_pinned_end_previous_and_gaps(tmp_path):
    p, _ = _small(tmp_path)
    lay = p.cu_layout()
    a, b, spi = lay['sub-a'], lay['sub-b'], lay['sub-spi']
    assert a == (0, 48) and b == (48, 72)
    assert spi[0] + spi[1] == 864                       # flush with the end
    # B leaves: with the previous layout A stays at 0 and nothing else moves
    ops.take_off_air(p, 'C002')
    assert p.cu_layout({'sub-a': 0, 'sub-spi': spi[0]})['sub-a'] == (0, 48)
    # a station after the one that leaves keeps its place instead of moving down
    p2, _ = _small(tmp_path)
    ops.take_off_air(p2, 'C001')                        # A (CU 0-47) leaves
    prev = {'sub-b': 48, 'sub-spi': spi[0]}
    assert p2.cu_layout(prev)['sub-b'] == (48, 72)      # B does not slide to 0
    assert p2.cu_layout()['sub-b'] == (0, 72)           # a fresh start packs it
    # pinned position, and overlaps are refused
    p3, _ = _small(tmp_path)
    ops.set_start_address(p3.subchannel('sub-b'), '400')
    assert p3.cu_layout()['sub-b'] == (400, 72) and p3.cu_layout()['sub-a'] == (0, 48)
    ops.set_start_address(p3.subchannel('sub-b'), '20')
    with pytest.raises(ValueError):
        ops.set_start_address(p3.subchannel('sub-a'), '0') or p3.cu_layout()
    assert any(i['code'] == 'cu-position' and i['severity'] == 'error' for i in checker.check(p3))
    with pytest.raises(ops.OpError):
        ops.set_start_address(p3.subchannel('sub-a'), '900')
    ops.set_start_address(p3.subchannel('sub-a'), '')
    assert p3.subchannel('sub-a').get('startaddress') is None
    if _DABMUX:
        from odr_mux.validate import check_with_dabmux
        p4, _ = _small(tmp_path)
        assert check_with_dabmux(p4.mux.dumps(), _DABMUX)['ok']


def test_plan_keeps_positions_from_the_running_mux(tmp_path):
    from odr_mux.workspace import Workspace
    p, d = _small(tmp_path)
    rc = _FakeRC(reconfigure='ok', layout='sub-a:0:48 sub-b:48:72 sub-spi:852:12')
    try:
        (d / 'conf.mux').write_text(_SMALL_MUX % rc.port)
        ws = Workspace({'state_dir': str(tmp_path / 'st'), 'project_root': str(d), 'mux_path': str(d / 'conf.mux'),
                        'supervisor_paths': [], 'run_commands': True, 'dabmux_restart': 'none'})
        ws.edit(lambda p: ops.take_off_air(p, 'C001'), 't', 'A off')
        plan = ws.live_plan()
        assert plan['mode'] == 'reconfigure' and not plan.get('moves'), plan
        assert 'keep their CU position' in ' '.join(plan['changes'])
        pos = ws.cu_positions()
        assert pos['measured'] and pos['live']['sub-b'] == 48 and pos['draft']['sub-b'] == 48
        # A sits in the middle: no gap is big enough for a much bigger B, so odr-dabmux restarts to
        # pack everything again (the total still fits)
        ws.discard()
        def grow(p):
            p.subchannel('sub-b').set('bitrate', '384')
            p.subchannel('sub-b').set('protection', '1')
        ws.edit(grow, 't', 'B up')
        rc.layout = 'sub-b:0:72 sub-a:300:48 sub-spi:852:12'
        ws._layout_cache = None
        plan = ws.live_plan()
        assert plan['mode'] == 'restart' and 'pack' in plan['why'], plan
    finally:
        rc.close()


def test_test_tone_input_and_writer(tmp_path):
    import os
    import struct
    import threading
    from odr_mux import tone
    from odr_mux.encoders import Args, input_of, set_input
    # settings live in the FIFO's name
    t = tone.validate({'mode': 'ebu', 'freq': '440', 'level': '-12'})
    path = tone.path_for(str(tmp_path), 'P05', t)
    assert path.endswith('/P05.ebu.440Hz.-12dB.fifo') and tone.parse(path) == t
    assert tone.parse('/x/P05.dls') is None
    for bad in ({'mode': 'noise'}, {'freq': 5}, {'level': 3}, {'freq': 'x'}):
        with pytest.raises(ValueError):
            tone.validate(bad)
    # ebu: left breaks for 250 ms every 3 s, right never does
    pcm = tone.render(t, 48000, 2)
    assert len(pcm) == 3 * 48000 * 4
    s = struct.unpack('<%dh' % (len(pcm) // 2), pcm)
    peak = lambda xs: max(abs(x) for x in xs)
    assert peak(s[2 * 2400:2 * 9600:2]) == 0 and peak(s[2 * 2400 + 1:2 * 9600:2]) > 8000   # 50-200 ms
    assert abs(peak(s[2 * 24000::2]) - 32767 * 10 ** (-12 / 20)) < 50
    # the encoder reads the FIFO as a raw file input that survives the writer going away
    a = Args.parse(['odr-audioenc', '--gst-uri=http://x/y', '-b', '64', '-e', 'tcp://127.0.0.1:9001'])
    set_input(a, 'tone', path)
    assert input_of(a) == ('file', 'input', path) and a.get('format') == 'raw' and a.has('fifo-silence')
    set_input(a, 'gstreamer', 'http://x/z')
    assert input_of(a)[0] == 'gstreamer' and a.get('format') is None and not a.has('fifo-silence')
    # a station switched to the tone and back
    p = Project.load(MP2, MP2 / 'conf.mux', [MP2 / 'supervisor' / 'odr-encoders.conf'], settings={'tone_dir': str(tmp_path)})
    st = next(x for x in p.stations() if x['feed'] == 'local' and x['kind'] == 'audio')
    ops.update_station(p, st['id'], {'encoder': {'input_kind': 'tone', 'tone': {'mode': 'sine', 'freq': 1000, 'level': -18}}})
    e = p.station(st['id'])['encoder']
    assert e['input_kind'] == 'tone' and e['tone'] == {'mode': 'sine', 'freq': 1000, 'level': -18}
    assert e['input'].startswith(str(tmp_path) + '/')
    with pytest.raises(ops.OpError):
        ops.update_station(p, st['id'], {'encoder': {'input_kind': 'tone', 'tone': {'freq': 99999}}})
    ops.update_station(p, st['id'], {'encoder': {'input_kind': 'gstreamer', 'input': 'http://example.com/live'}})
    e = p.station(st['id'])['encoder']
    assert e['input_kind'] == 'gstreamer' and e['tone'] is None
    # a new station on the tone
    r = ops.add_station(p, {'label': 'Tone test', 'sid': '0x2EEF', 'codec': 'hev2', 'bitrate': 48, 'feed': 'local',
                            'encoder': {'input_kind': 'tone', 'tone': {'mode': 'lr', 'freq': 400, 'level': -20}}})
    e = p.station('2EEF')['encoder']
    assert e['tone'] == {'mode': 'lr', 'freq': 400, 'level': -20} and e['input'].endswith('.lr.400Hz.-20dB.fifo')
    # the service feeds what the live config asks for, in real time, and stops when it no longer does
    want = {'on': True}

    class _WS:
        configured = True

        def live(self):
            enc = {'input': path, 'tone': t, 'rate': 48000, 'channels': 2}
            return type('P', (), {'stations': lambda self: [{'encoder': enc if want['on'] else None}]})()
    svc = tone.ToneService(_WS(), {})
    svc.sync()
    got = bytearray()
    fd = os.open(path, os.O_RDONLY)     # the encoder side
    import time
    end = time.monotonic() + 0.6
    while time.monotonic() < end:
        got += os.read(fd, 65536)
    assert svc.status(path) == 'playing'
    # 0.6 s plus the 0.2 s written ahead, at 192000 bytes a second
    assert 0.6 * 192000 < len(got) < 1.0 * 192000
    want['on'] = False
    svc.sync()
    assert svc.status(path) is None
    os.close(fd)
    svc.stop()


def test_regional_service_shares_audio_and_opts_out(tmp_path):
    from datetime import datetime
    from odr_mux import scheduler as sm
    p, _ = _small(tmp_path)
    text = p.mux.dumps()
    cu = p.cu_used()
    with pytest.raises(ops.OpError):
        ops.share_audio(p, 'C002', 'C002')
    with pytest.raises(ops.OpError):
        ops.share_audio(p, 'C002', 'E2C00003')                       # not audio
    ops.share_audio(p, 'C002', 'C001', 'now')
    # B's service stays on air on A's subchannel; B's own subchannel waits off air and frees its CU
    assert p.component('comp-b').get('subchannel') == 'sub-a' and p.subchannel('sub-b') is None
    assert p.cu_used() == cu - 72
    assert p.station('C001')['component_uid'] == 'comp-a'           # A keeps its own component as primary
    assert p.station('C002') is None and not ops.offair_stations(p)
    assert ops.shared_stations(p) == [{'id': 'C002', 'label': 'B', 'with': 'C001', 'with_label': 'A', 'type': 'dabplus',
                                       'bitrate': 96, 'cu': 72, 'since': 'now'}]
    with pytest.raises(ops.OpError, match='share'):
        ops.take_off_air(p, 'C001')                                  # B still uses its audio
    with pytest.raises(ops.OpError):
        ops.share_audio(p, 'C001', 'E2C00003')
    if _DABMUX:
        from odr_mux.validate import check_with_dabmux
        assert check_with_dabmux(p.mux.dumps(), _DABMUX)['ok']
    # editing B while it shares keeps it sharing
    ops.edit_off_air(p, 'C002', lambda q: q.service('srv-b').set('label', 'B Ulster', quoted=True))
    assert ops.shared_stations(p)[0]['label'] == 'B Ulster' and p.component('comp-b').get('subchannel') == 'sub-a'
    # own audio again: everything back where it was
    ops.put_on_air(p, 'C002')
    p.service('srv-b').set('label', 'B', quoted=True)
    assert p.mux.dumps() == text
    # the scheduler: an evening opt-out, then sharing again
    ops.share_audio(p, 'C002', 'C001')
    shared_text = p.mux.dumps()
    acts = [sm._action({'type': 'own', 'station': 'C002'}, 1), sm._action({'type': 'label', 'station': 'C002', 'label': 'B Local'}, 2)]
    with pytest.raises(sm.ScheduleError):
        sm._action({'type': 'share', 'station': 'C002'}, 1)
    rev = sm.snapshot(p, acts)
    assert rev == [{'type': 'label', 'station': 'C002', 'label': 'B', 'shortlabel': None},
                   {'type': 'share', 'station': 'C002', 'with': 'C001'}]
    sm.run_actions(p, acts)
    assert p.station('C002')['label'] == 'B Local' and p.component('comp-b').get('subchannel') == 'sub-b'
    sm.run_actions(p, rev)
    import re
    nosince = lambda t: re.sub(r'\n\s*since "[^"]*"', '', t)
    assert nosince(p.mux.dumps()) == nosince(shared_text)
    # a rename while it shares works on its (on-air) service
    sm.run_actions(p, [sm._action({'type': 'label', 'station': 'C002', 'label': 'B Eve'}, 1)])
    assert ops.shared_stations(p)[0]['label'] == 'B Eve'


def test_dynpty_triggers_announcement_on_change():
    from odr_mux.dynpty import DynPty, DynPtyError, announce_matches, validate
    import pytest as _p
    conf = validate({'enabled': True, 'url': 'http://x/y', 'default': 'keep',
                     'announce': {'cluster': 'news', 'match': 'News'}})
    assert conf['announce'] == {'cluster': 'news', 'match': 'News'}
    with _p.raises(DynPtyError):
        validate({'announce': {'cluster': 'bad name', 'match': 'x'}})
    with _p.raises(DynPtyError):
        validate({'announce': {'cluster': 'news', 'match': ''}})
    assert announce_matches('news', 'News') and not announce_matches('Music', 'News')

    class RC:
        def __init__(self):
            self.sets = []

        def set(self, m, p, v):
            self.sets.append((m, p, v))
    d = DynPty.__new__(DynPty)
    d._ann = {}
    rc = RC()
    ann = conf['announce']
    assert d._announce('s', ann, 'Music', rc).get('action') is None      # first poll, no match: leave alone
    assert d._announce('s', ann, 'News', rc)['action'] == 'started'
    assert d._announce('s', ann, 'News', rc).get('action') is None       # still news: nothing sent
    assert d._announce('s', ann, 'Music', rc)['action'] == 'stopped'
    assert d._announce('s', ann, 'Music', rc).get('action') is None
    assert rc.sets == [('news', 'active', 1), ('news', 'active', 0)]


def test_dynpty_delay_uses_dabmux_timers_and_delays_pty(monkeypatch):
    import time as _t
    from odr_mux import dynpty
    from odr_mux.dynpty import DynPty, DynPtyError, validate
    import pytest as _p
    assert validate({'delay': '2.5'})['delay'] == 2.5
    with _p.raises(DynPtyError):
        validate({'delay': 61})

    class RC:
        pty = '10'

        def __init__(self):
            self.sets = []

        def set(self, m, p, v):
            self.sets.append((m, p, v))

        def set_many(self, cmds):
            self.sets.extend(cmds)
            for m, p, v in cmds:
                if p == 'pty':
                    RC.pty = str(v)

        def get(self, m, p):
            return RC.pty
    rc = RC()
    d = DynPty.__new__(DynPty)
    d._ann, d._pty_due, d.status, d.cfg = {}, {}, {}, {}
    ann = {'cluster': 'news', 'match': 'news'}
    assert d._announce('s', ann, 'News', rc, 3)['action'] == 'started'
    assert d._announce('s', ann, 'Music', rc, 3)['action'] == 'stopped'
    assert rc.sets == [('news', 'start_in', 3000), ('news', 'stop_in', 3000)]

    class St:
        def station(self, k):
            return {'service_uid': 'srv-a'}

        def service(self, uid):
            return {'pty': '10'}

    class WS:
        def live(self):
            return St()
    d.ws = WS()
    monkeypatch.setattr(dynpty.RemoteControl, 'from_project', classmethod(lambda cls, p, c=None: rc))
    monkeypatch.setattr(dynpty, 'evaluate', lambda conf: {'value': 'News', 'pty': 1, 'why': 'rule'})
    rc.sets.clear()
    out = d.poll('s', validate({'url': 'http://x/', 'delay': 0.3}))
    assert out.get('pending') == 1 and rc.sets == []          # not yet
    d.poll('s', validate({'url': 'http://x/', 'delay': 0.3}))  # same value again: no second timer
    _t.sleep(0.6)
    assert rc.sets == [('srv-a', 'ptysd', 'dynamic'), ('srv-a', 'pty', 1)]
    # flips back within the delay: nothing goes on air
    rc.sets.clear()
    monkeypatch.setattr(dynpty, 'evaluate', lambda conf: {'value': 'Music', 'pty': 10, 'why': 'rule'})
    d.poll('s', validate({'url': 'http://x/', 'delay': 0.3}))
    monkeypatch.setattr(dynpty, 'evaluate', lambda conf: {'value': 'News', 'pty': 1, 'why': 'rule'})
    d.poll('s', validate({'url': 'http://x/', 'delay': 0.3}))
    _t.sleep(0.6)
    assert rc.sets == []


def test_features_report_shared_components():
    from odr_mux.livectl import RemoteControl
    rc = RemoteControl(telnet_port=1)
    rc.modules = lambda: {'mux': ['reconfigure', 'layout', 'shared_components']}
    assert rc.features()['shared_components'] is True
    rc.modules = lambda: {'mux': ['reconfigure']}
    assert rc.features()['shared_components'] is False


def test_dabmux_restarts_after_ui_build(tmp_path):
    import json as _j
    import time as _t
    from odr_mux.dabmuxwatch import AutoRestart

    class WS:
        configured = True
        restarts = 0

        def restart_dabmux(self):
            WS.restarts += 1
            return ['restarted odr-dabmux (supervisor)']
    status = tmp_path / 'dabmux.json'
    ar = AutoRestart(WS(), {'state_dir': str(tmp_path)}, str(status))
    assert ar.tick() is None                                   # nothing armed: nothing happens
    ar.arm('build')
    t0 = ar.armed()['at']
    (tmp_path / 'update-request').write_text('dabmux-build\n')
    assert ar.tick() == 'waiting'                              # updater hasn't picked it up
    (tmp_path / 'update-request').unlink()
    status.write_text(_j.dumps({'state': 'idle', 'message': 'old', 'updated_at': t0 - 5}))
    assert ar.tick() == 'waiting'                              # status is from before the request
    status.write_text(_j.dumps({'state': 'running', 'message': 'Building…', 'updated_at': t0 + 1}))
    assert ar.tick() == 'waiting' and WS.restarts == 0
    status.write_text(_j.dumps({'state': 'idle', 'message': 'odr-dabmux 5.5.1-mm1 is installed.', 'updated_at': t0 + 2}))
    assert ar.tick() == 'restarted' and WS.restarts == 1
    assert ar.armed() is None and ar.result()['ok']
    assert ar.tick() is None and WS.restarts == 1              # only once
    # a failed build restarts nothing
    ar.arm('build')
    status.write_text(_j.dumps({'state': 'error', 'message': 'make failed', 'updated_at': _t.time() + 1}))
    assert ar.tick() == 'failed' and WS.restarts == 1 and not ar.result()['ok']
    # built but not activated: nothing to restart
    ar.arm('build')
    status.write_text(_j.dumps({'state': 'idle', 'message': 'Built x (not activated).', 'updated_at': _t.time() + 1}))
    assert ar.tick() == 'skipped' and WS.restarts == 1
    # a marker that never gets an answer is dropped after a few hours
    ar.arm('build')
    assert ar.tick(now=_t.time() + 4 * 3600) == 'expired' and ar.armed() is None


def test_schedule_slots_per_day():
    from datetime import datetime
    from odr_mux import scheduler as sm
    # weekdays 18-20, but Fridays 12-14 as well, and 18-22 instead of 18-20
    ev = sm.validate({'name': 'Opt-out', 'repeat': 'weekly', 'actions': [{'type': 'own', 'station': '2501'}],
                      'slots': [{'days': [0, 1, 2, 3], 'start': '18:00', 'end': '20:00'},
                                {'days': [4], 'start': '12:00', 'end': '14:00'},
                                {'days': [4], 'start': '18:00', 'end': '22:00'}]})
    assert ev['days'] == [0, 1, 2, 3, 4] and len(ev['slots']) == 3
    fri = datetime(2026, 12, 18)            # a Friday
    assert sm.next_start(ev, fri.replace(hour=9)) == fri.replace(hour=12)
    assert sm.end_of(ev, fri.replace(hour=12)) == fri.replace(hour=14)
    assert sm.next_start(ev, fri.replace(hour=13)) == fri.replace(hour=18)
    assert sm.end_of(ev, fri.replace(hour=18)) == fri.replace(hour=22)
    assert sm.occurrence(ev, fri.replace(hour=19)) == fri.replace(hour=18)
    thu = datetime(2026, 12, 17)
    assert sm.end_of(ev, thu.replace(hour=18)) == thu.replace(hour=20)
    assert sm.next_start(ev, thu.replace(hour=21)) == fri.replace(hour=12)
    # "Run now" between slots ends with the slot that started last
    assert sm.end_of(ev, fri.replace(hour=12, minute=30, second=7)) == fri.replace(hour=14)
    # slots that run at the same time are refused, also across midnight
    with pytest.raises(sm.ScheduleError, match='overlap'):
        sm.validate({**ev, 'slots': [{'days': [4], 'start': '18:00', 'end': '22:00'},
                                     {'days': [4], 'start': '21:00', 'end': '23:00'}]})
    with pytest.raises(sm.ScheduleError, match='overlap'):
        sm.validate({**ev, 'slots': [{'days': [6], 'start': '23:00', 'end': '02:00'},
                                     {'days': [0], 'start': '01:00', 'end': '03:00'}]})
    with pytest.raises(sm.ScheduleError, match='Time slot 2'):
        sm.validate({**ev, 'slots': [{'days': [0], 'start': '18:00', 'end': '20:00'}, {'days': [], 'start': '10:00'}]})
    # an event saved before slots existed works as one slot
    old = {'name': 'x', 'repeat': 'weekly', 'days': [0, 4], 'start': '18:00', 'end': '20:00', 'actions': []}
    assert sm.next_start(old, thu.replace(hour=21)) == fri.replace(hour=18)
    assert sm.end_of(old, fri.replace(hour=18)) == fri.replace(hour=20)


def test_scheduler_runs_each_slot(tmp_path):
    from datetime import datetime
    from odr_mux import scheduler as sm
    rc = _FakeRC()
    try:
        ws, root = _live_ws(tmp_path, rc.port)
        a = [s for s in ws.live().stations() if s['kind'] != 'data'][0]
        sch = sm.Scheduler(ws, ws.cfg)
        sch.create({'name': 'Friday', 'repeat': 'weekly', 'actions': [{'type': 'label', 'station': a['id'], 'label': 'Opt Out'}],
                    'slots': [{'days': [0, 1, 2, 3], 'start': '18:00', 'end': '20:00'},
                              {'days': [4], 'start': '12:00', 'end': '14:00'},
                              {'days': [4], 'start': '18:00', 'end': '22:00'}]}, now=datetime(2026, 12, 18, 9, 0))
        label = lambda: ws.live().station(a['id'])['label']
        for t, want in (((12, 0, 20), 'Opt Out'), ((14, 0, 5), a['label']), ((17, 0), a['label']),
                        ((18, 0, 10), 'Opt Out'), ((20, 30), 'Opt Out'), ((22, 0, 5), a['label'])):
            sch.tick(datetime(2026, 12, 18, *t))
            assert label() == want, (t, sch.overview()['history'][:1])
        assert [h['phase'] for h in reversed(sch.overview()['history'])] == ['start', 'end', 'start', 'end']
    finally:
        rc.close()


def test_watchdog_restarts_what_supervisor_gave_up_on(tmp_path):
    from odr_mux.watchdog import Watchdog

    class Sup:
        def __init__(self):
            self.calls = []

        def start(self, n):
            self.calls.append(('start', n))

        def restart(self, n):
            self.calls.append(('restart', n))

    class WS:
        progress = {}

        def __init__(self):
            self.sup = Sup()

        def supervisor(self):
            return self.sup

    ws = WS()
    w = Watchdog(ws, {'state_dir': str(tmp_path)})
    w.sync = True
    st = [{'id': '2501', 'audio_program': 'enc-a', 'pad_program': 'pad-a'},
          {'id': '2502', 'audio_program': 'enc-b', 'pad_program': None}]
    w.set_helper('dlplus', '2501', True)
    w.set_helper('shown-only', '2501', False)
    t = 1000.0
    procs = {'enc-a': {'statename': 'FATAL'}, 'pad-a': {'statename': 'STOPPED'}, 'enc-b': {'statename': 'RUNNING', 'start': t - 5},
             'dlplus': {'statename': 'EXITED'}, 'shown-only': {'statename': 'FATAL'}}
    w.tick(st, procs, {}, now=t)
    assert ws.sup.calls == [('start', 'enc-a'), ('start', 'dlplus')]     # not STOPPED, not unwatched
    w.tick(st, procs, {}, now=t + 5)                                      # waits before trying again
    assert len(ws.sup.calls) == 2
    w.tick(st, procs, {}, now=t + 11)
    assert ws.sup.calls[2:] == [('start', 'enc-a'), ('start', 'dlplus')]
    w.tick(st, procs, {}, now=t + 11 + 20)                               # 2nd wait is longer (30 s)
    assert len(ws.sup.calls) == 4
    assert [x['name'] for x in w.log()][:2] == ['dlplus', 'enc-a'] and w.log()[0]['why'] == 'exited'
    # an encoder that runs but odr-dabmux gets nothing from: restarted after nodata_secs
    w.settings(nodata_secs=60)
    procs['enc-b']['start'] = t
    snap = {'2502': {'input_state': 'NoData'}}
    w.tick(st, procs, snap, now=t + 100)
    w.tick(st, procs, snap, now=t + 150)
    assert ('restart', 'enc-b') not in ws.sup.calls
    w.tick(st, procs, snap, now=t + 161)
    assert ws.sup.calls[-1] == ('restart', 'enc-b') and 'no data' in w.log()[0]['why']
    # nothing during an Apply, nothing when turned off
    n = len(ws.sup.calls)
    ws.progress = {'running': True}
    w.tick(st, procs, {}, now=t + 5000)
    ws.progress = {}
    w.settings(enabled=False)
    w.tick(st, procs, {}, now=t + 6000)
    assert len(ws.sup.calls) == n
    # helpers follow a station's new SId
    w.rename_station('2501', '2601')
    assert w.helpers_of('2601') == ['dlplus', 'shown-only']


def test_new_stations_get_a_named_folder_that_can_be_renamed(tmp_path):
    p = Project.load(MPBNL)
    r = ops.add_station(p, {'label': 'Radio Nova 80s!', 'sid': '0x24FF', 'codec': 'hev2', 'bitrate': 48,
                            'encoder': {'input': 'http://x/y.mp3'}})
    st = p.station(r['station'])
    assert Path(st['encoder']['mot_dir']).name == 'radio-nova-80s'
    assert st['ptag'] == 'P27'                       # the tag (comments, stats, ports) is unchanged
    # a folder name is never shared, and an old P## folder can take a name too
    assert ops.new_folder(p, 'Radio Nova 80s') == 'radio-nova-80s-2'
    assert ops.folder_name('Raidió R-R') == 'raidio-r-r'
    one = p.station('2491')
    old = one['encoder']['mot_dir']
    pa = Args.parse(p.program(one['audio_program']).argv)
    pa.set('write-icy-text', old.rstrip('/') + '/INFO.dls')
    p.program(one['audio_program']).argv = pa.to_argv()
    res = ops.rename_folder(p, '2491', 'mpb-radio-1', check_disk=False)
    one = p.station('2491')
    assert one['encoder']['mot_dir'].endswith('/mot/mpb-radio-1')
    assert one['encoder']['slide_dir'].rstrip('/').endswith('/mot/mpb-radio-1/slide')
    assert one['encoder']['dls_files'] == [one['encoder']['mot_dir'] + '/INFO.dls']
    assert Args.parse(p.program(one['audio_program']).argv).get('write-icy-text').endswith('/mpb-radio-1/INFO.dls')
    assert res['fs'] == [{'op': 'move_many', 'moves': [{'from': old.rstrip('/'), 'to': one['encoder']['mot_dir']}]}]
    with pytest.raises(ValueError):
        ops.rename_folder(p, '2491', 'radio-nova-80s', check_disk=False)   # taken by the new station
    with pytest.raises(ValueError):
        ops.rename_folder(p, '2491', '../etc', check_disk=False)


def test_removing_a_station_in_keep_mode_moves_nobody_else():
    p = Project.load(MP2)
    ids = [s['id'] for s in p.stations() if s['kind'] in ('audio', 'dmb')]
    before = {s['id']: (s['subchannel_uid'], s['port'], s['ptag']) for s in p.stations()}
    pl = renumber.plan(p, ids, remove=[ids[1]], mode='keep')
    assert not [s for s in pl['stations'] if s['moved'] or s['changes']]      # nothing to list but the removal
    assert [i['label'] for i in pl['impact']] == [pl['removed'][0]['label']]
    # a real move among the rest still shows
    order = [ids[0], ids[3], ids[2]] + ids[4:]
    moved = {s['id'] for s in renumber.plan(p, order, remove=[ids[1]], mode='keep')['stations'] if s['moved']}
    assert moved == {ids[2], ids[3]}
    renumber.apply(p, ids, remove=[ids[1]], mode='keep')
    for s in p.stations():
        assert (s['subchannel_uid'], s['port'], s['ptag']) == before[s['id']]


def _add_enc(p, name, port, sock):
    f = next(iter(p.sups.values()))
    f.add_program(name, {'autostart': 'true'}, argv=['/usr/local/bin/odr-audioenc', '--gst-uri=http://x/y', '-b', '48',
                                                     f'--pad-socket={sock}', '-e', f'tcp://127.0.0.1:{port}'])
    f.add_program(name.replace('audio', 'pad'), {'autostart': 'true'},
                  argv=['/usr/local/bin/odr-padenc', '--dir=/tmp/x', f'--output={sock}'])


def test_removing_a_station_removes_every_encoder_that_feeds_it():
    p = Project.load(MP2)
    st = p.station('2501')
    _add_enc(p, 'odr-audioencoder-second', st['port'], 'second')        # a 2nd encoder on its port
    fs = []
    renumber._remove_station(p, st, fs, 'x')
    gone = {f['name'] for f in fs if f['op'] == 'stop_program'}
    assert {st['audio_program'], st['pad_program'], 'odr-audioencoder-second', 'odr-padencoder-second'} <= gone
    names = {sec.program for sec in p.programs()}
    assert not names & gone
    assert all(s['audio_program'] in names for s in p.stations())        # the others keep theirs


def test_left_over_encoders_are_found_but_off_air_ones_are_not():
    p = Project.load(MP2)
    _add_enc(p, 'odr-audioencoder-ghost', 9999, 'ghost')                  # no station takes port 9999
    off = p.station('2502')
    ops.take_off_air(p, '2502')
    left = {x['name'] for x in ops.leftover_encoders(p)}
    assert left == {'odr-audioencoder-ghost', 'odr-padencoder-ghost'}
    owners = ops.encoder_owners(p)
    assert owners[off['audio_program']] == '2502' and owners[off['pad_program']] == '2502'
    assert ops.leftover_encoders(p, keep=['odr-audioencoder-ghost']) == []     # attached by hand: kept
    res = ops.remove_programs(p, sorted(left))
    assert set(res['removed']) == left and not ops.leftover_encoders(p)
