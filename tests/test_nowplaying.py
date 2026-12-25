"""Now playing: input parsers, DLS templates, timing, and the early-slide timeline."""
import json
from pathlib import Path

import pytest

from odr_mux.nowplaying import engine as E
from odr_mux.nowplaying import render as R
from odr_mux.nowplaying import sources as S
from odr_mux.nowplaying import text as T
from odr_mux.nowplaying.timing import Timing


# ------------------------------------------------------------------------------------------ parsers
def test_mairlist_segue_countdown_and_next_song():
    data = {'Items': [
        {'State': 'played', 'Title': 'Old', 'Artist': 'X', 'Type': 'Music'},
        {'State': 'playing', 'Title': 'Fading', 'Artist': 'Y', 'Type': 'Music', 'PlaybackPosition': 200, 'Duration': 210},
        {'State': 'playing', 'Title': 'Dog Days', 'Artist': '', 'Type': 'Music', 'Duration': 215.3,
         'PlaybackPosition': 42.1, 'PlaybackEnd': 209.8, 'Markers': {'FadeOut': 211, 'CueOut': 214},
         'Attributes': {'ARTISTS': 'Florence;The Machine', 'Date': '2009-01-01', 'Album': 'Lungs'}},
        {'State': 'queued', 'Title': 'Station ID', 'Type': 'Jingle'},
        {'State': 'queued', 'Title': 'Next One', 'Artist': 'BeyoncÃ©', 'Type': 'Music', 'Time': '09:03:12'},
    ]}
    r = S.parse_mairlist(data, {})
    assert r['current']['title'] == 'Dog Days'               # the later of two "playing" items
    assert r['current']['artist'] == 'Florence / The Machine'
    assert r['current']['remaining'] == pytest.approx(167.7)  # to PlaybackEnd, not the end of the file
    assert r['current']['year'] == '2009' and r['current']['album'] == 'Lungs'
    assert r['upcoming']['title'] == 'Next One' and r['upcoming']['artist'] == 'Beyoncé'
    with pytest.raises(S.SourceError):
        S.parse_mairlist({'nope': 1}, {})
    assert S.parse_mairlist({'Items': [{'State': 'queued', 'Title': 'a'}]}, {})['current'] is None


def _mrl_item(i, title, artist, length, typ='Music', **kw):
    return {'ID': i, 'Title': title, 'Artist': artist, 'Type': typ, 'Duration': length,
            'Markers': {'CueIn': 0, 'FadeOut': length - 3, 'StartNext': length - 4}, **kw}


def test_mremotelist_reads_the_on_air_channel_and_marks_unsure_answers():
    items = [_mrl_item('1', 'Prev', 'A', 200), _mrl_item('2', 'Now', 'B', 180, Filename='C:\\m\\B;C - Now.mp3'),
             _mrl_item('3', 'Jingle', '', 10, 'Jingle'), _mrl_item('4', 'Later', 'D', 190)]
    data = {'Items': [items[0], items[1], items[3]], 'Timing': {'Length': 999, 'Remaining': 50},
            'OnAir': [{'Channel': '1', 'Name': 'FM', 'Running': True, 'Song': {'ID': '2'},
                       'Items': [items[0], items[1], items[2], items[3]],
                       'Timing': {'Start': 'x', 'Length': 177, 'Remaining': 60}}]}
    r = S.parse_mremotelist(data, {})
    assert r['current']['title'] == 'Now'
    assert r['current']['artist'] == 'B / C'          # both artists from the file name
    assert r['upcoming']['title'] == 'Later'          # the jingle is skipped
    # remaining: 60 - (CueIn + Length - StartNext) = 60 - (177 - 176)
    assert r['current']['remaining'] == pytest.approx(59)
    assert not r.get('unsure')
    data['OnAir'][0]['Song'] = {'ID': '1'}            # the channel's song disagrees with its length
    assert S.parse_mremotelist(data, {}).get('unsure')
    data['OnAir'][0]['Running'] = False
    assert S.parse_mremotelist(data, {'station': 'fm'})['current'] is None
    with pytest.raises(S.SourceError):
        S.parse_mremotelist(data, {'station': 'AM'})


def test_azuracast_station_pick_live_dj_and_swap():
    one = {'station': {'id': 1, 'name': 'Radio', 'shortcode': 'radio'}, 'is_online': True,
           'live': {'is_live': True, 'streamer_name': 'DJ Bob'},
           'now_playing': {'sh_id': 9, 'duration': 0, 'elapsed': 40, 'remaining': 0, 'playlist': '',
                           'song': {'text': 'Title Here - Artist Here', 'artist': '', 'title': '', 'art': 'ftp://no'}},
           'playing_next': {'playlist': 'Jingles', 'song': {'artist': 'S', 'title': 'Sweep'}}}
    two = json.loads(json.dumps(one))
    two['station'] = {'id': 2, 'name': 'Two', 'shortcode': 'two'}
    with pytest.raises(S.SourceError):
        S.parse_azuracast([one, two], {})
    r = S.parse_azuracast([one, two], {'station': 'radio', 'swap_outside': True})
    assert r['current']['artist'] == 'Artist Here' and r['current']['title'] == 'Title Here'
    r = S.parse_azuracast(one, {})
    assert (r['current']['artist'], r['current']['title']) == ('Title Here', 'Artist Here')
    assert r['current']['remaining'] is None and 'art' not in r['current']   # a live DJ: no countdown
    assert r['presenter'] == 'DJ Bob' and r['upcoming']['category'] == 'Jingles'
    one['now_playing'].update(duration=200, remaining=None, elapsed=50, playlist='General',
                              song={'artist': 'A', 'title': 'T', 'art': 'https://x/a.jpg'})
    r = S.parse_azuracast(one, {'music_playlists': ['Hits']})
    assert r['current']['remaining'] == 150 and r['current']['category'] == 'General'
    assert S.parse_azuracast({**one, 'is_online': False}, {})['current'] is None


RB_INFO = '\ufeff<?xml version="1.0"?><Info><Playback state="play" pos="42100" len="215000" playlistpos="7"/>' \
          '<Options repeat_list="1"/><CurrentTrack><TRACK ARTIST="A;B" TITLE="Song" FILENAME="C:\\Music\\x.mp3" ' \
          'OUTRO="200" FT_IDX="1"/></CurrentTrack><NextTrack><TRACK ARTIST="N" TITLE="Next" FILENAME="n.mp3"/></NextTrack></Info>'
RB_LIST = '<Playlist><TRACK INDEX="6" FILENAME="a.mp3" ARTIST="a" TITLE="a"/>' \
          '<TRACK INDEX="7" FILENAME="C:\\Music\\x.mp3" ARTIST="A" TITLE="Song"/>' \
          '<TRACK INDEX="8" FILENAME="C:\\Jingles\\id.mp3" ARTIST="Stn" TITLE="ID"/>' \
          '<TRACK INDEX="9" FILENAME="ad.mp3" ARTIST="Ad" TITLE="Buy"/></Playlist>'


def test_radioboss_outro_categories_and_wrapping_playlist():
    tags = {'ad.mp3': 'commercial'}
    r = S.parse_radioboss(RB_INFO, RB_LIST, {}, lambda fn: tags.get(fn))
    assert r['current']['artist'] == 'A / B'
    assert r['current']['remaining'] == pytest.approx(157.9)     # to the outro, not the end
    assert r['current']['category'] == 'music'
    assert r['upcoming']['title'] == 'a'                          # jingle folder and ad skipped, then wraps
    assert S.parse_radioboss(RB_INFO, RB_LIST, {'use_crossfade': False}, lambda f: None)['current']['remaining'] == pytest.approx(172.9)
    assert S.parse_radioboss(RB_INFO, None, {})['upcoming']['title'] == 'Next'
    with pytest.raises(S.SourceError, match='password'):
        S.parse_radioboss('\ufeffWrong password', None, {})
    assert S.parse_radioboss(RB_INFO.replace('state="play"', 'state="paused"'), None, {})['current'] is None
    assert S.rb_category('C:\\x.mp3', 'stationid') == 'station id'
    assert S.rb_category('x.mp3', 'MyType') == 'MyType'
    assert S.rb_category('x.mp3', None, '2') == 'commercial'


def test_custom_json_and_stream_titles():
    data = {'now': {'a': 'Art', 't': 'Tit', 'len': 200, 'pos': 50}, 'next': [{'text': 'N - Song'}]}
    r = S.parse_json(data, {'fields': {'artist': 'now.a', 'title': 'now.t', 'duration': 'now.len',
                                       'elapsed': 'now.pos', 'nextText': 'next.0.text'}})
    assert r['current']['remaining'] == 150 and r['upcoming'] == {**r['upcoming'], 'artist': 'N', 'title': 'Song'}
    assert S.parse_json({}, {'fields': {'title': 'x'}})['current'] is None
    r = S.parse_icy('Song Name - The Band', {'order': 'title_artist'})
    assert (r['current']['artist'], r['current']['title']) == ('The Band', 'Song Name')
    assert S.parse_icy('Breakfast Show', {})['current']['category'] == 'text'
    r = S.parse_icy('', {}, {'artist': 'X', 'title': 'Y'})
    assert r['current']['artist'] == 'X'


# ------------------------------------------------------------------------------------------ text
def test_templates_groups_case_and_dlplus_offsets():
    v = {'title': 'Dog Days', 'artist': 'Florence', 'station': 'Radio'}
    text, tags = T.finish(T.render('"{Title}"[ by {ARTIST}]', v))
    assert text == '"Dog Days" by FLORENCE'
    assert tags == [(1, 1, 8), (4, 14, 8)]
    text, tags = T.finish(T.render('"{Title}"[ by {ARTIST}]', {'title': 'Jingle'}))
    assert text == '"Jingle"'                        # the group without a value is dropped
    text, tags = T.finish(T.render('Call <tag41>01 234 5678</tag41>', {}))
    assert tags == [(41, 5, 11)]
    with pytest.raises(T.TemplateError):
        T.render('{nope}', {})
    assert T.problem('[{title}') and T.problem('<tag1>x') and not T.problem('{artist} - {title}')
    # UTF-8 offsets when odr-padenc sends the text as it is
    text, tags = T.finish(T.render('{artist} - {title}', {'artist': 'Beyoncé', 'title': 'Halo'}), 'utf-8')
    assert tags == [(4, 0, 8), (1, 11, 4)]
    text, tags = T.finish(T.render('{artist} - {title}', {'artist': 'A' * 120, 'title': 'Long title'}))
    assert len(text) <= 128 and text.endswith('Long') and tags[-1][0] == 1 and tags[-1][1] + tags[-1][2] == len(text)
    f = T.dls_file('A - B', [(4, 0, 1), (1, 4, 1)], True, 1, True)
    assert 'DL_PLUS_TAG=4 0 0' in f and 'DL_PLUS_ITEM_TOGGLE=1' in f and f.endswith('A - B\n')
    from odr_mux.monitor import parse_dls_text
    assert parse_dls_text(f)['artist'] == 'A'


def test_timing_matches_the_worked_examples():
    t = Timing('aaclc', 48000, 24)
    assert round(t.bytes_per_second) == 924 and round(t.lead(20480), 1) == 23.5
    t = Timing('he', 48000, 32)
    assert round(t.bytes_per_second) == 624 and round(t.lead(20480), 1) == 34.4
    assert Timing('mp2', 48000, 0).ok() is False


def test_validate_keeps_the_password_and_checks_templates():
    old = {'source': {'password': 'secret'}}
    c = E.validate({'enabled': True, 'source': {'kind': 'mairlist', 'url': 'http://h:9300/playlist/0/content'}}, old)
    assert c['source']['password'] == 'secret' and E.masked(c)['source']['password'] == ''
    with pytest.raises(E.NowPlayingError):
        E.validate({'dls': {'template': '{artist'}})
    with pytest.raises(E.NowPlayingError):
        E.validate({'enabled': True, 'source': {'kind': 'mairlist', 'url': ''}})
    with pytest.raises(E.NowPlayingError):
        E.validate({'dls': {'cycle': ['ok', '<tag1>bad']}})


# ------------------------------------------------------------------------------------------ timeline
class Playout:
    """A fake playout: songs back to back, reported with a countdown and the next song."""

    def __init__(self, songs):
        self.songs = songs       # [(start, end, artist, title)]
        self.t = 0.0

    def poll(self, conf, tags=None):
        for i, (a, b, artist, title) in enumerate(self.songs):
            if a <= self.t < b:
                nxt = self.songs[i + 1] if i + 1 < len(self.songs) else None
                return S.record(S.track(title, artist, category='Music', remaining=b - self.t),
                                S.track(nxt[3], nxt[2], category='Music') if nxt else None, key=title)
        return S.record(None, None)


def _engine(tmp_path, monkeypatch, conf):
    np_dir = tmp_path / 'mot' / 'np-slides'
    dls = tmp_path / 'mot' / 'INFO.dls'
    n = E.NowPlaying(None, {'state_dir': str(tmp_path / 'state')}, realtime=False)
    n.put('1001', E.validate(conf))
    run = E.Run(n, '1001')
    run.conf = n.get('1001')
    run.info = {'label': 'Radio Test', 'dls_file': str(dls), 'np_dir': str(np_dir), 'ready': True,
                'encoder': {'codec': 'aaclc', 'rate': 48000, 'pad': 24}}
    run.timing = Timing('aaclc', 48000, 24)
    return n, run, np_dir, dls


def test_early_slide_lands_with_its_song(tmp_path, monkeypatch):
    play = Playout([(0, 60, 'Artist A', 'Song A'), (60, 240, 'Artist B', 'Song B'), (240, 400, 'Artist C', 'Song C')])
    monkeypatch.setattr(S, 'poll', play.poll)
    n, run, np_dir, dls = _engine(tmp_path, monkeypatch, {
        'enabled': True, 'delay': 10, 'source': {'kind': 'json', 'url': 'http://x/', 'fields': {'title': 't'}, 'poll': 5},
        'dls': {'template': '{artist} - {title}', 'fallback': '{station}', 'cycle': ['Call the studio'],
                'np_secs': 20, 'msg_secs': 8},
        'slides': {'interval': 10, 'carousel': False}})
    sends, dls_seen = [], []
    for step in range(0, 1300):
        now = step * 0.25
        play.t = now
        run.tick(now)
        for f in sorted(np_dir.glob('np-*')) if np_dir.is_dir() else []:
            sends.append((now, run.last_sent['title']))
            f.unlink()                     # odr-padenc takes it
        if dls.exists():
            label = dls.read_text().strip().split('\n')[-1]
            if not dls_seen or dls_seen[-1][1] != label:
                dls_seen.append((now, label))
    log = list(reversed(run.log))
    whats = [e['what'] for e in log]
    # A was already playing when the manager started: its slide at once; B's early by its lead before
    # it reaches DAB air at 70 s, then skipped on arrival
    assert sends[0][1] == 'Artist A - Song A' and sends[0][0] <= 1
    early_b = [s for s in sends if s[1] == 'Artist B - Song B']
    size = run.cache['artist b|song b']['size']
    assert early_b and abs(early_b[0][0] - (70 - run.lead(size))) <= 1.0
    assert 'early' in whats and 'skipped' in whats
    # nothing of A's went out between B's early slide and B's arrival
    assert not [s for s in sends if early_b[0][0] < s[0] < 70 and s[1] != 'Artist B - Song B']
    # no repeat started that would still be crossing the PAD when B's early slide was due
    before = [s for s in sends if s[0] < early_b[0][0] and s[1] == 'Artist A - Song A']
    assert all(s[0] + run.on_air(run.cache['artist a|song a']['size']) <= early_b[0][0] + 0.3 for s in before)
    # DLS follows the delay, then cycles through the extra message
    assert dls_seen[0][1] == 'Artist A - Song A' and dls_seen[0][0] <= 1
    b = next(t for t, l in dls_seen if l == 'Artist B - Song B')
    assert 69 <= b <= 70
    assert any(l == 'Call the studio' for t, l in dls_seen)
    assert 'DL_PLUS_ITEM_RUNNING=1' in dls.read_text()


def test_hold_ends_when_the_announced_song_never_comes(tmp_path, monkeypatch):
    # the playout says B is next in 30 s, then plays A on (B dropped)
    class Liar(Playout):
        def poll(self, conf, tags=None):
            if self.t < 25:
                return S.record(S.track('Song A', 'Artist A', category='Music', remaining=30 - self.t),
                                S.track('Song B', 'Artist B', category='Music'), key='a')
            return S.record(S.track('Song A', 'Artist A', category='Music', remaining=None), None, key='a')
    play = Liar([])
    monkeypatch.setattr(S, 'poll', play.poll)
    n, run, np_dir, dls = _engine(tmp_path, monkeypatch, {
        'enabled': True, 'delay': 0, 'source': {'kind': 'json', 'url': 'http://x/', 'fields': {'title': 't'}},
        'slides': {'interval': 5, 'carousel': False}})
    for step in range(0, 500):
        now = step * 0.25
        play.t = now
        run.tick(now)
        for f in np_dir.glob('np-*') if np_dir.is_dir() else []:
            f.unlink()
    msgs = [e['msg'] for e in run.log]
    assert any('has not arrived 45 s' in m for m in msgs)
    assert run.early is None and run.last_sent['title'] == 'Artist A - Song A'


def test_slides_render_and_fit_the_budget(tmp_path):
    fonts = R.Fonts(tmp_path)
    assert fonts.missing() == ['font1.ttf', 'font2.ttf']
    for lid in R.LAYOUTS:
        img, warns = R.render(lid, R.Context({'artist': 'A' * 80, 'title': 'T'}), fonts)
        data, ext = R.encode(img, 12000)
        assert img.size == (320, 240) and len(data) <= 12000
    img, warns = R.render('default', R.Context({'artist': 'A', 'title': 'T'}), fonts)
    assert any('Proxima' in w for w in warns)
    with pytest.raises(R.RenderError):
        R.fit_slide(b'GIF89a....', 20000)


def test_items_before_the_next_song_count_towards_its_start():
    base = [{'State': 'playing', 'Title': 'Now', 'Artist': 'A', 'Type': 'Music', 'Duration': 100, 'PlaybackPosition': 40}]
    r = S.parse_mairlist({'Items': base + [{'State': 'queued', 'Title': 'ID', 'Type': 'Jingle', 'Duration': 6},
                                           {'State': 'queued', 'Title': 'Ad', 'Type': 'Advertising', 'Duration': 30},
                                           {'State': 'queued', 'Title': 'Next', 'Artist': 'B', 'Type': 'Music'}]}, {})
    assert r['upcoming']['title'] == 'Next' and r['upcoming']['gap'] == pytest.approx(36)
    r = S.parse_mairlist({'Items': base + [{'State': 'queued', 'Title': 'Live talk', 'Type': 'Voice'},
                                           {'State': 'queued', 'Title': 'Next', 'Artist': 'B', 'Type': 'Music'}]},
                         {'skip': ['voice']})
    assert r['upcoming']['gap'] is None        # unknown length: no early slide for it
    r = S.parse_mairlist({'Items': base + [{'State': 'queued', 'Title': 'Next', 'Artist': 'B', 'Type': 'Music'}]}, {})
    assert r['upcoming']['gap'] == 0


def test_url_mode_dls_is_described_with_its_dl_plus_tags():
    raw = ('##### parameters { #####\nDL_PLUS=1\nDL_PLUS_ITEM_TOGGLE=0\nDL_PLUS_ITEM_RUNNING=1\n'
           'DL_PLUS_TAG=1 1 9\nDL_PLUS_TAG=4 13 2\n##### parameters } #####\n"Waterfalls" TLC\n')
    d = E.describe_dls(E._clean_dls(raw))
    assert d['text'] == '"Waterfalls" TLC'
    assert [(t['name'], t['text']) for t in d['tags']] == [('title', 'Waterfalls'), ('artist', 'TLC')]
    assert E.describe_dls('Just text\n') == {'text': 'Just text', 'tags': []}
