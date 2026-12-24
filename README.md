# MPBNL Multiplex WebFrontend (ODR Mux Manager)

A self-hosted web UI to **monitor and manage an ODR-DabMux multiplex** and the
`odr-audioenc` / `odr-padenc` encoders that supervisor runs for it. It installs as the
`odr-mux-manager` service and command, next to (and separate from) the MPBNL SPI WebFrontend.

Point it at your mux folder (e.g. `/home/ryan/dab` with `conf.mux`, `supervisor/`, `mot/`) and
it imports what is there, without changing anything until you click **Apply**.

## What it does

- **On air (main page)**:
  - live L/R levels per station (from the odr-dabmux management port, so no extra sockets)
  - input buffer state, and encoder up/down (supervisord)
  - DLS and slides **decoded from the mux's own EDI output**, i.e. what is really broadcast
  - the CU bar, with unapplied changes shown striped
  - silence, dead-encoder and no-data alerts; stations with problems sort to the top
- **Dashboard** (made for phones): every station in one list, problems first, with its PTY (and a
  dynamic PTY change that's waiting), any announcement it is sending, L/R levels and DLS; plus
  capacity used, odr-dabmux up/down, off-air stations and a reminder of unapplied changes.
  Station monitors see their own stations only.
- **Processes**: every program supervisor runs, by station: encoders, and helpers such as DL Plus
  or now-playing scripts, with their state, uptime, log, and Restart/Start/Stop.
  - **Watchdog**: supervisor's `autorestart` gives up on a program that fails quickly a few times
    (FATAL), e.g. an encoder whose stream is down. The watchdog starts station encoders and watched
    helpers again after 10 s, 30 s, 1, 2 and then every 5 minutes, and can restart an audio encoder
    that runs but has sent odr-dabmux no data for a while (60 s by default; 0 turns it off).
    Programs stopped on purpose are left alone; nothing is touched during an Apply.
  - **Attach** any program (also one defined outside the mux's supervisor files) to a station:
    it is watched, its state shows in the station's alerts, and removing the station offers to
    remove it from the config too.
  - **Add helper**: name, command, directory and user; written into one of the mux's supervisor
    files as a staged change that starts on Apply. Helpers in those files can be edited or deleted.
- **Now playing** (per station, for stations encoded here): DLS text with DL Plus and slides made
  from what is playing, sent by the station's own odr-padenc.
  - **Inputs**: mAirList, mRemoteList, AzuraCast, RadioBOSS, any JSON address (map its fields), or
    the station's own stream (its ICY title, split as "Artist - Title" or "Title - Artist").
    Or take a ready-made slide and an ODR-format DLS file from two URLs.
  - **Delay**: the text and slides change when listeners hear the song, not when the playout starts it.
  - **DLS**: build the text from blocks (`{Artist} - {Title}`, `"{Title}" {Artist}`, `{TITLE}` in
    capitals, `[ by {Artist}]` left out when empty), a between-songs text for jingles and ads, and
    messages shown in turn while a song plays (studio number, website…) with DL Plus tags such as
    phone or email so receivers can act on them.
  - **Slides**: eight designs drawn at 320×240 and kept under a size you choose (20 kB by default), with
    the cover from the playout (or iTunes, if you allow it), the station's logos, a between-songs slide,
    and a carousel of extra slides (backgrounds, ads, promos) shown between now-playing slides.
  - **Sent early**: from the PAD bandwidth (codec, rate, PAD length, DLS share) the manager works out
    how long a slide takes to reach receivers and hands it to odr-padenc that much before the song
    reaches DAB air, counting the jingles and ads before it; a slide log shows every decision.
    For this odr-padenc reads a folder the manager feeds one slide at a time
    (`--dir <folder>/np-slides --sleep 0 --erase`), set up from the tab as a staged change that can be undone.
  - The *DAB SLS Generator* design is ported from [mrwish7's DAB-SLS-Generator](https://github.com/mrwish7/DAB-SLS-Generator)
    (GPL-3.0) and credited where you pick it. Poppins and Roboto Condensed (SIL OFL) are included.
    Most designs use **Proxima Nova**, a commercial font that is not shipped: an admin uploads the
    licensed `font1.ttf` (regular) and `font2.ttf` (bold) under **Settings → Slide fonts**; until
    then those designs are drawn in Poppins. Slides need Pillow (installed with the manager).
- **Station folders**: a station's slides, DLS and stream-title file live in a folder named after
  the station (`mot/radio-nova`), not its slot (`mot/P05`), so renumbering or moving subchannels never
  moves them. Existing `P##` folders can be renamed one by one or all at once (**DLS & slides → Folder**);
  the paths in odr-padenc and odr-audioenc change with them and the folder moves on Apply.
- **CU map**: where every subchannel sits in the 864 CU, on air now and after Apply. Drag a block
  (or pick in the list) to fix its start CU or put it at the end; the page shows which on-air
  stations would move before anything is saved, and saves to the draft like any other change.
  Needs odr-dabmux built with the manager's patches; a stock one ignores fixed positions.
- **Stations**:
  - edit service, subchannel/protection (live CU), components and secondary components
  - encoders: GStreamer/VLC/ALSA/JACK/file input, picked from what your odr-audioenc build supports
  - codec: DAB+ AAC/HE/HEv2 or **MP2 with psy model and channel mode**
  - PAD, DLS and slide settings; type the DLS text and add or remove slides right on the page
    (written into the station's files at once, no Apply)
  - **built-in test tone** as an input, for testing before launch: sine, EBU stereo ident, or
    left/right/both, at any frequency and level. The manager plays it into a FIFO that odr-audioenc
    reads as a raw file input (`tone_dir` in the config, default `/var/tmp/odr-mux-manager-tones`),
    so it works with any odr-audioenc build; with the manager stopped the encoder sends silence
- **Regional services that share audio** (e.g. Radio 2 and Radio 2 Ulster):
  - set the regional one up as its own station, then **Share audio** with the main station: its
    service stays on air with its own name and SId but points at the main station's subchannel;
    its own subchannel and encoders wait ready and its CU are freed
  - **Own audio** gives it its own subchannel back; a **Regional opt-out** on the Schedule page
    does that for a window (e.g. 18:00-20:00) and shares again at the end. A weekly event can have
    several time slots, each with its own days, start and end: e.g. weekdays 18:00-20:00, and on
    Fridays 12:00-14:00 plus a longer 18:00-22:00
  - with the patched odr-dabmux both directions go on air live, without a restart
- **Local ↔ external feed**:
  - stations fed by EDI/ZMQ from another machine get no encoders
  - switching a station to external parks its encoders; switching back restores them exactly
- **Remove / reorder with renumbering**:
  - by default, numbers stay as they are and only the order changes
  - optional "close gaps": remove station 9 and 10→9, 11→10 …; service/subchannel/component names,
    subchannel id, port, `mot/P##`, stats and DLS paths and `# P##` comments all shift
  - an **impact report** lists everything outside the manager that has to be repointed
  - folders are renamed in two steps; external feeds keep their port
- **Linking & FI**, **other ensembles**, **announcement clusters**, and per-service announcement support.
- **One Journaline/SPI stream under several stations**: tick the stations on the data service and
  radios tuned to them offer it, with the data sent once. Needs odr-dabmux built with the manager's
  patches (Settings → odr-dabmux); with a stock odr-dabmux the option is hidden.
- **Live announcements**: start/stop a cluster (News, Traffic…) on air from the Announcements page,
  optionally stopping by itself after N minutes, through the odr-dabmux remote control. A station's
  Dynamic PTY settings can also start a cluster while a JSON value matches (e.g. `OnAir[0].Items[0].Type`
  is `News`) and stop it when it no longer does, optionally after a delay for audio that runs behind
  the JSON. One cluster switches all of its types together, so
  use a separate cluster per type you want to trigger on its own; services take part by ticking the
  type and listing the cluster id on their Service tab.
- **Data services**:
  - SPI, **Journaline**, TPEG, Broadcast Website, packet slideshow, or custom
  - each one points at a generator's `.dat` file and sets packet address, data groups and user-app signalling
- **DMB radio/TV (T-DMB)**:
  - any ffmpeg input: files, HLS/RTMP/SRT/HTTP streams, capture devices (v4l2, DeckLink, ALSA…)
    or test sources, with an input format and extra input options
  - ffmpeg encodes H.264 Baseline + AAC; the manager packs it as T-DMB (MPEG-4 Systems: IOD in the
    PMT, OD + BIFS scene in SL sections, SL-packetized PES), adds Reed-Solomon (204,188) + the
    interleaver (byte-exact with odr-dabmux's original DMB code), and feeds a non-blocking FIFO at
    exactly the subchannel rate (null-packet stuffing)
  - the audio/video split is worked out from the subchannel size after the packaging overhead,
    and a subchannel that's too small is refused
  - checked by decoding the stream back out of odr-dabmux's output with GPAC
- **Checks**:
  - over capacity, invalid UEP/EEP combinations, short labels odr-dabmux rejects, garbled labels (auto-fix)
  - codec or bitrate mismatch between encoder and subchannel
  - port clashes, log names that don't match the program, linkage pointing at itself, …
- **Apply**:
  - shows a diff (secrets masked) and takes a backup
  - writes files atomically, then `supervisorctl reread/update` (only changed encoders restart)
    and restarts odr-dabmux when the mux changed
  - **one-click rollback**, folder moves included
- **Backup & restore** (admin): the whole setup as one .zip: mux and supervisor files, dynamic PTY
  rules, the schedule, now-playing settings and pictures, the Processes watchdog list and the manager's
  settings, optionally users (password hashes), stream keys and
  PAD content (DLS files, slides). Stream keys are left out unless you tick them; on restore they are
  filled back in from the server where the URL matches. On a server that already has a mux the
  config is restored into the draft, so you see the diff and Apply it as usual; on a new server it
  is written into an empty folder you choose, paths are moved to that folder, and it is imported.
- **Users**:
  - admin, editor, viewer (read-only), and **station monitor**: confidence monitoring of assigned
    stations only (levels, DLS, slides, encoder state), filtered server-side
- **Network**:
  - listens on `127.0.0.1` or `0.0.0.0`; the installer asks, admins can change it later
  - a change must be confirmed on the new address within 60 s, or it reverts

## Install

```bash
git clone https://github.com/ryanginn/ODR-Mux-Manager.git
cd ODR-Mux-Manager
sudo ./install.sh
```

The installer asks for:
- the listen address (`127.0.0.1` / `0.0.0.0`)
- the port (default **8092**; the SPI generator uses 8090)
- the user to run as, which must be able to edit your mux folder

It prints a first-run link with a setup token (`sudo odr-mux-manager setup-token`).

For DMB with HE-AAC, the installer can also build a **private ffmpeg** with libx264 and libfdk_aac
(`sudo ./install.sh --with-ffmpeg`, about 10 minutes). It goes into `/opt/odr-mux-manager/ffmpeg`,
stays off the system PATH (your system ffmpeg is untouched), and the manager is pointed at it.
libfdk_aac is "nonfree": that binary may be used but not redistributed.

Supervisor access: the service user must be able to use `/var/run/supervisor.sock`. Set
`chmod=0770` and `chown=root:<group>` under `[unix_http_server]` in `supervisord.conf`.

## Updating

**Settings → Updates** has *Check for updates* and *Update now* (admins only). It needs an install made
from a git checkout. The web UI only drops a request file; a root-only systemd path unit
(`odr-mux-manager-update.path`) runs `/usr/local/sbin/odr-mux-manager-update`. That fetches the
repository and branch recorded at install time (root-owned `/etc/odr-mux-manager/update.conf`, not
changeable from the UI) and re-runs `install.sh --yes`, which keeps your current settings. The mux and
encoders keep running; only the web UI restarts. From a shell: `sudo odr-mux-manager-update check|apply`.

## Ports it uses or reads

| What | Default |
| :-- | :-- |
| Web UI | 8092 |
| odr-dabmux management (read) | `general.managementport` from your mux (12720) |
| On-air decoder (read) | the mux's EDI TCP output (`listenport`, e.g. 9201) |
| supervisord | its unix socket |

## Development

```bash
pip install flask cheroot pyzmq Pillow pytest
python3 -m pytest tests
python3 -m odr_mux check /path/to/dab        # station list + checks on the command line
```

The tests cover:
- byte-identical round trips of real configs
- renumbering, and apply/rollback on a real folder
- the DMB coder against odr-dabmux's reference code, and the T-DMB structure (plus a GPAC decode when GPAC is installed)
- DLS and slide decoding from a capture of real odr-dabmux output
- the API's role scoping and secret handling
