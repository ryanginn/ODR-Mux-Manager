"""Now playing: per-station settings, pictures, carousel, previews; slide fonts (Settings)."""
from __future__ import annotations

import base64
import binascii
import io
import re
import time
from pathlib import Path

from flask import current_app, jsonify, request, send_file

from .. import ops
from ..nowplaying import engine as E
from ..nowplaying import render as R
from ..nowplaying import sources as S
from ..nowplaying import text as T
from ..nowplaying.timing import Timing
from ..secrets import mask
from . import ApiError, audit, current_user, json_body, require
from .api import _draft_for, _edit, _need_project, _pad_station, _station_edit, bp, cfg, ws


def npe() -> E.NowPlaying:
    n = current_app.config.get('NOWPLAYING')
    if n is None:
        raise ApiError('Now playing is not available.')
    return n


def _b64(body) -> bytes:
    try:
        return base64.b64decode(str(body.get('data') or ''), validate=True)
    except (binascii.Error, ValueError):
        raise ApiError('The file could not be read.')


def _info(sid):
    """What the station looks like in the draft and in the running mux."""
    p, off = _draft_for(sid)
    st = p.station(sid)
    if not st:
        raise ApiError('Station not found.', 404)
    draft = npe().station_info(st)
    live = None
    try:
        lst = ws().live().station(sid)
        live = npe().station_info(lst) if lst else None
    except Exception:
        pass
    return st, draft, live, off


@bp.get('/api/stations/<sid>/nowplaying')
@require()
def np_get(sid):
    _pad_station(sid)
    n = npe()
    st, draft, live, off = _info(sid)
    enc = st.get('encoder') or {}
    conf = n.get(sid)
    t = Timing(enc.get('codec'), enc.get('rate'), enc.get('pad'), E.parse_label_ins(enc.get('label_ins')))
    status = n.status(sid)
    return jsonify(
        config=E.masked(conf), status=status, layouts=R.layout_list(), kinds=S.KINDS,
        default_skip=S.DEFAULT_SKIP, default_music=S.DEFAULT_MUSIC, json_fields=S.JSON_FIELDS,
        fields=sorted(k for k in T.FIELDS), tag_names=T.TAG_NAMES,
        assets={k: True for k in n.assets(sid)}, carousel=n.carousel_list(sid),
        fonts_missing=[{'file': f, 'name': R.REQUIRED_FONTS[f]} for f in n.fonts.missing()],
        have_pil=R.HAVE_PIL,
        station={'label': st.get('label'), 'local': st.get('feed') == 'local', 'offair': off,
                 'has_pad': bool(st.get('pad_program')), 'input': mask(enc.get('input') or ''),
                 'icy_file': enc.get('icy_text'), 'dls_file': draft['dls_file']},
        padenc={'np_dir': draft['np_dir'], 'dir': draft['slide_dir'], 'ready_draft': draft['ready'],
                'ready_live': bool(live and live['ready']), 'sleep': enc.get('sleep'), 'erase': enc.get('erase')},
        timing=t.describe() if t.ok() else None,
        can_edit=_can_write(sid), can_setup=current_user()['role'] in ('admin', 'editor'))


def _can_write(sid) -> bool:
    try:
        _pad_station(sid, write=True)
        return True
    except ApiError:
        return False


@bp.put('/api/stations/<sid>/nowplaying')
@require()
def np_put(sid):
    _pad_station(sid, write=True)
    n = npe()
    old = n.configs().get(sid)
    try:
        conf = E.validate(json_body(), old)
    except E.NowPlayingError as e:
        raise ApiError(str(e))
    if old and old.get('padenc_before') is not None:
        conf['padenc_before'] = old['padenc_before']
    n.put(sid, conf)
    audit('station.nowplaying', sid, {'enabled': conf['enabled'], 'mode': conf['mode'],
                                      'input': conf['source']['kind'], 'layout': conf['slides']['layout']})
    return np_get(sid)


@bp.post('/api/stations/<sid>/nowplaying/test')
@require()
def np_test(sid):
    """Ask the input once with the settings on the page (not saved) and show the DLS it would give."""
    _pad_station(sid, write=True)
    n = npe()
    try:
        conf = E.validate({**json_body(), 'enabled': True}, n.configs().get(sid))
    except E.NowPlayingError as e:
        return jsonify(ok=False, error=str(e))
    st, draft, live, off = _info(sid)
    run = E.Run(n, sid)
    run.conf, run.info = conf, draft
    if conf['mode'] == 'url':
        out = {'ok': True}
        try:
            if conf['url']['slide']:
                data = S.fetch(conf['url']['slide'], {}, R.MAX_BYTES * 40, 'image/*')
                fitted, ext = R.fit_slide(data, conf['slides']['budget'])
                out['slide'] = {'size': len(data), 'sent_size': len(fitted), 'kind': ext,
                                'passed_through': fitted == data,
                                'src': f'data:image/{"png" if ext == "png" else "jpeg"};base64,'
                                       + base64.b64encode(fitted).decode()}
            if conf['url']['dls']:
                out['dls_file'] = E._clean_dls(S.fetch(conf['url']['dls'], {}, 16384).decode('utf-8', 'replace'))
                out['dls'] = E.describe_dls(out['dls_file'])
        except (S.SourceError, R.RenderError) as e:
            return jsonify(ok=False, error=str(e))
        return jsonify(out)
    try:
        t0 = time.time()
        rec = S.poll(run.poll_conf(), n.tags)
        took = time.time() - t0
    except S.SourceError as e:
        return jsonify(ok=False, error=str(e))
    run.answered = True
    run.history = [(0.0, rec)]
    runs, item, music, vals = run.dls_now(1.0 + conf['delay'])
    text, tags = T.finish(runs, run.unit())
    return jsonify(ok=True, record=rec, took=round(took, 2), music=music,
                   next_music=bool(rec.get('upcoming')) and run.is_music(rec['upcoming']) if rec.get('upcoming') else False,
                   dls={'text': text, 'tags': [{'type': c, 'name': T.TAG_NAMES.get(c, str(c)),
                                                'text': text.encode('utf-8')[s:s + l].decode('utf-8', 'replace') if run.unit() == 'utf-8' else text[s:s + l]}
                                               for c, s, l in tags]})


@bp.post('/api/stations/<sid>/nowplaying/dls-preview')
@require()
def np_dls_preview(sid):
    """A template with example values, for the block editor."""
    _pad_station(sid)
    body = json_body()
    st = _draft_for(sid)[0].station(sid) or {}
    vals = T.sample_values({'station': st.get('label') or 'Station', 'station_short': st.get('shortlabel') or '',
                            'presenter': 'Presenter'})
    try:
        runs = T.render(str(body.get('template') or ''), vals)
    except T.TemplateError as e:
        return jsonify(ok=False, error=str(e))
    text, tags = T.finish(runs)
    return jsonify(ok=True, text=text, length=len(text),
                   tags=[{'type': c, 'name': T.TAG_NAMES.get(c, str(c)), 'text': text[s:s + l]} for c, s, l in tags])


@bp.get('/api/stations/<sid>/nowplaying/url-slide')
@require()
def np_url_slide(sid):
    """The slide last read from the slide URL, as it is sent."""
    _pad_station(sid)
    us = npe().url_slide(sid)
    if not us:
        raise ApiError('No slide read from the URL yet.', 404)
    return send_file(io.BytesIO(us['data']), mimetype='image/png' if us['ext'] == 'png' else 'image/jpeg', max_age=0)


@bp.get('/api/stations/<sid>/nowplaying/preview')
@require()
def np_preview(sid):
    """A slide drawn with the layout asked for: the song on air now, else an example."""
    _pad_station(sid)
    if not R.HAVE_PIL:
        raise ApiError('Slides need Pillow: install python3-pil (or pip install Pillow).')
    n = npe()
    conf = n.get(sid)
    layout = request.args.get('layout') or conf['slides']['layout']
    colour = request.args.get('colour') or conf['slides'].get('colour') or ''
    if colour and not re.fullmatch(r'#[0-9a-fA-F]{6}', colour):
        colour = ''
    opts = {'colour': colour, 'idle_colour': conf['slides'].get('idle_colour')}
    assets = n.assets(sid)
    if request.args.get('idle'):
        img, warns = R.render_idle(R.Context({}, None, assets, opts)), []
    else:
        status = n.status(sid) or {}
        cur = ((status.get('on_air') or {}).get('current')) if status else None
        if cur and cur.get('title'):
            vals, art = {'title': cur.get('title'), 'artist': cur.get('artist', '')}, n.cover(cur, conf['slides'].get('itunes'))
        else:
            vals, art = {'title': 'Song Title', 'artist': 'Artist Name'}, None
        try:
            img, warns = R.render(layout, R.Context(vals, art, assets, opts), n.fonts)
        except R.RenderError as e:
            raise ApiError(str(e))
    data, ext = R.encode(img, conf['slides']['budget'])
    resp = send_file(io.BytesIO(data), mimetype='image/png' if ext == 'png' else 'image/jpeg', max_age=0)
    resp.headers['X-Slide-Size'] = str(len(data))
    resp.headers['X-Slide-Warnings'] = ' | '.join(warns)[:900].encode('ascii', 'replace').decode()
    return resp


@bp.route('/api/stations/<sid>/nowplaying/assets/<name>', methods=['GET', 'PUT', 'DELETE'])
@require()
def np_asset(sid, name):
    n = npe()
    if request.method == 'GET':
        _pad_station(sid)
        try:
            p = n.asset_path(sid, name)
        except E.NowPlayingError as e:
            raise ApiError(str(e), 404)
        if not p.is_file():
            raise ApiError('Not found.', 404)
        return send_file(p, mimetype='image/png' if p.read_bytes()[:4] == b'\x89PNG' else 'image/jpeg', max_age=0)
    _pad_station(sid, write=True)
    try:
        n.put_asset(sid, name, None if request.method == 'DELETE' else _b64(json_body()))
    except E.NowPlayingError as e:
        raise ApiError(str(e))
    audit('station.nowplaying.picture', sid, {'name': name, 'removed': request.method == 'DELETE'})
    return jsonify(assets={k: True for k in n.assets(sid)})


@bp.post('/api/stations/<sid>/nowplaying/carousel')
@require()
def np_carousel_add(sid):
    _pad_station(sid, write=True)
    body = json_body()
    try:
        name = npe().carousel_add(sid, str(body.get('name') or 'slide'), _b64(body))
    except E.NowPlayingError as e:
        raise ApiError(str(e))
    audit('station.nowplaying.carousel', sid, {'added': name})
    return jsonify(carousel=npe().carousel_list(sid))


@bp.route('/api/stations/<sid>/nowplaying/carousel/<name>', methods=['GET', 'DELETE'])
@require()
def np_carousel_item(sid, name):
    n = npe()
    if request.method == 'GET':
        _pad_station(sid)
        p = n.carousel_dir(sid) / Path(name).name
        if not p.is_file():
            raise ApiError('Not found.', 404)
        return send_file(p, max_age=0)
    _pad_station(sid, write=True)
    try:
        n.carousel_remove(sid, name)
    except E.NowPlayingError as e:
        raise ApiError(str(e), 404)
    audit('station.nowplaying.carousel', sid, {'removed': name})
    return jsonify(carousel=n.carousel_list(sid))


@bp.post('/api/stations/<sid>/nowplaying/padenc')
@require('editor')
def np_padenc(sid):
    """Point odr-padenc at the now-playing slide folder (or back), as a change in the draft. Its
    current slides can be copied into the carousel first."""
    _need_project()
    n = npe()
    body = json_body()
    on = bool(body.get('on'))
    conf = n.configs().get(sid) or E.validate({}, None)
    copied = []
    if on and body.get('import_slides'):
        st = _draft_for(sid)[0].station(sid)
        d = ((st or {}).get('encoder') or {}).get('slide_dir')
        if d and Path(d).is_dir():
            for f in sorted(Path(d).iterdir())[:E.MAX_CAROUSEL]:
                if f.suffix.lower() in E.IMAGE_EXT and f.is_file() and not f.name.startswith('.'):
                    try:
                        copied.append(n.carousel_add(sid, f.name, f.read_bytes()))
                    except (E.NowPlayingError, OSError):
                        pass
    res = {}

    def fn(p):
        try:
            r = ops.nowplaying_pad(p, sid, on, conf.get('padenc_before'))
        except ValueError as e:
            raise ApiError(str(e))
        res.update(r)
        return r['fs']
    _station_edit(sid, fn, f'station {sid}: odr-padenc {"sends now-playing slides" if on else "back to its own slide folder"}')
    conf = dict(n.configs().get(sid) or conf)
    conf['padenc_before'] = res.get('before')
    n.put(sid, conf)
    audit('station.nowplaying.padenc', sid, {'on': on, 'copied': len(copied)})
    out = np_get(sid).get_json()
    out['copied'] = copied
    return jsonify(out)


# ---------------------------------------------------------------- slide fonts (Settings)
FONT_SLOTS = R.REQUIRED_FONTS


def _font_dir() -> Path:
    return Path(cfg()['state_dir']) / 'fonts'


@bp.get('/api/slide-fonts')
@require('viewer')
def fonts_get():
    d = _font_dir()
    return jsonify(slots=[{'file': f, 'name': name, 'uploaded': (d / f).is_file()} for f, name in FONT_SLOTS.items()],
                   have_pil=R.HAVE_PIL)


@bp.put('/api/slide-fonts/<name>')
@require('admin')
def fonts_put(name):
    if name not in FONT_SLOTS:
        raise ApiError('Unknown font slot.', 404)
    data = _b64(json_body())
    if len(data) > 10 * 1024 * 1024:
        raise ApiError('Fonts are at most 10 MB.')
    if not (data[:4] in (b'\x00\x01\x00\x00', b'OTTO', b'true')):
        raise ApiError('Upload a TrueType (.ttf) or OpenType (.otf) font.')
    if R.HAVE_PIL:
        try:
            R.ImageFont.truetype(io.BytesIO(data), 20)
        except OSError:
            raise ApiError('This font cannot be read.')
    d = _font_dir()
    d.mkdir(parents=True, exist_ok=True)
    E._write(d / name, data)
    npe().fonts._cache.clear()
    for run in list(npe().runs.values()):
        with run.lock:
            run.cache.clear()
    audit('settings.font', name, {'size': len(data)})
    return fonts_get()


@bp.delete('/api/slide-fonts/<name>')
@require('admin')
def fonts_delete(name):
    if name not in FONT_SLOTS:
        raise ApiError('Unknown font slot.', 404)
    (_font_dir() / name).unlink(missing_ok=True)
    npe().fonts._cache.clear()
    audit('settings.font.remove', name)
    return fonts_get()


# ===================================================================== station folder names
@bp.get('/api/stations/<sid>/folder')
@require()
def folder_get(sid):
    _pad_station(sid)
    p, _ = _draft_for(sid)
    st = p.station(sid)
    if not st:
        raise ApiError('Station not found.', 404)
    md = (st.get('encoder') or {}).get('mot_dir')
    name = Path(md).name if md else None
    return jsonify(folder=md, name=name, parent=str(Path(md).parent) if md else None,
                   suggest=ops.folder_name(st.get('label') or ''), tagged=bool(name and ops._PTAG_FOLDER.match(name)))


@bp.post('/api/stations/<sid>/folder')
@require('editor')
def folder_rename(sid):
    """Rename a station's MOT folder (e.g. mot/P05 -> mot/radio-nova), as a change in the draft:
    its programs' paths change now, the folder moves when the change is applied."""
    _need_project()
    name = str(json_body().get('name') or '').strip()
    res = {}

    def fn(p):
        try:
            r = ops.rename_folder(p, sid, name, check_disk=True)
        except ValueError as e:
            raise ApiError(str(e))
        res.update(r)
        return r['fs']
    _station_edit(sid, fn, f'station {sid}: folder renamed to {name}')
    # the now-playing return path (padenc_before) points into the old folder: follow the move
    n = npe()
    conf = n.configs().get(sid)
    before = (conf or {}).get('padenc_before')
    if before and before.get('slide_dir'):
        conf = dict(conf)
        conf['padenc_before'] = dict(before, slide_dir=ops._swap_prefix(before['slide_dir'], res['old'], res['new']))
        n.put(sid, conf)
    audit('station.folder', sid, {'from': res.get('old'), 'to': res.get('new')})
    return folder_get(sid)


@bp.post('/api/folders/name-all')
@require('editor')
def folders_name_all():
    """Every on-air station whose folder is named after its P## slot gets one named after the station."""
    _need_project()
    done = []

    def fn(p):
        fs = []
        moves = []
        for st in p.stations():
            md = (st.get('encoder') or {}).get('mot_dir')
            if not md or not ops._PTAG_FOLDER.match(Path(md).name):
                continue
            name = ops.folder_name(st.get('label') or '')
            n, i = name, 2
            while n.lower() in ops.used_folders(p, but=st['id']) or (Path(md).parent / n).exists():
                n = f'{name}-{i}'
                i += 1
            try:
                r = ops.rename_folder(p, st['id'], n, check_disk=True)
            except ValueError:
                continue
            moves += r['fs'][0]['moves']
            done.append({'id': st['id'], 'label': st.get('label'), 'from': r['old'], 'to': r['new']})
        if moves:
            fs.append({'op': 'move_many', 'moves': moves})
        return fs
    _edit(fn, 'station folders named after their stations')
    if not done:
        raise ApiError('No station has a P## folder left to rename.')
    n = npe()
    for d in done:
        conf = n.configs().get(d['id'])
        before = (conf or {}).get('padenc_before')
        if before and before.get('slide_dir'):
            conf = dict(conf)
            conf['padenc_before'] = dict(before, slide_dir=ops._swap_prefix(before['slide_dir'], d['from'], d['to']))
            n.put(d['id'], conf)
    audit('station.folder.all', '', {'count': len(done)})
    return jsonify(renamed=done)
