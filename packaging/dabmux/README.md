# odr-dabmux patches

Patches the manager can build into odr-dabmux (Settings → odr-dabmux, or
`sudo odr-mux-manager-dabmux build`). They are licensed like ODR-DabMux itself:
GNU GPL version 3 or later.

## 0001-live-reconfiguration.patch

Adds one remote-control parameter to the `mux` module:

    set mux reconfigure 1     load the config file again and switch to it between two frames
    get mux reconfigure       result of the last one: ok | pending | rejected: … | failed: …

* The new config is checked like at startup before anything changes. A rejected config leaves the
  multiplexer exactly as it was.
* Subchannels whose input (same URI, same kind of input) already exists keep it: their sockets and
  buffers are not touched, so those stations carry on without a gap.
* New inputs are opened and inputs that are no longer used are closed.
* When a ZMQ input's bitrate changes, the frames it had buffered at the old size are dropped and it
  pre-buffers again (stock odr-dabmux stops with "Inconsistent ZMQ sizes" there). A frame of the
  wrong size in a ZMQ buffer is dropped with a warning instead of stopping the multiplexer.
* Subchannels that stay keep their start address (CU) in the CIF. Removing a station leaves a gap
  instead of moving everything after it; new or bigger subchannels take the lowest gap that fits.
  When nothing fits, the change is rejected and the manager restarts odr-dabmux instead.
* When the subchannels (FIG 0/1) or the services and their components (FIG 0/2) change, the
  reconfiguration is announced in the FIC first, as EN 300 401 clause 6.5 describes: FIG 0/0
  carries the change flags and the occurrence change (the CIF the new configuration starts at),
  and the next configuration's FIG 0/1 and 0/2 are sent with C/N = 1, in one FIB of every other
  frame. odr-dabmux switches exactly at that CIF, 5.76 s later (`reconfigure_announce_ms` in the
  general section, at most 5800; 0 switches at once without announcing). Meanwhile
  `get mux reconfigure` says `pending`. Changes that leave both alone (labels, PTY, linking,
  announcements...) switch at once.
* The ensemble id, ECC, transmission mode, FIG scheduler, outputs and the general and remotecontrol
  sections still need a restart.
* If opening a new input fails half-way, odr-dabmux exits, so supervisor starts it again with the
  new config. That is the same as a normal restart.

It also adds, for subchannels:

    startaddress 800          start at this CU (0 to 863)
    startaddress end          sit flush with the end of the CIF (e.g. SPI)

Pinned subchannels are placed first, then `end` ones from the top down, then the rest in the
lowest free gap, in file order. Without `startaddress` the layout is the usual one. A stock
odr-dabmux ignores the setting.

    get mux layout            uid:start:size (in CU) of each subchannel on air

## 0002-shared-packet-components.patch

Lets one packet-mode stream (Journaline, SPI, …) be listed under several services without sending it
more than once. Components of different services on the same packet subchannel with the same packet
address, DSCTy and data-group mode get one SCId: FIG 0/2 lists it as a secondary component under each
of those services, FIG 0/3 describes it once, and each service keeps its own FIG 0/13 user-application
entry. A stock odr-dabmux gives every such component its own SCId, all pointing at the same packet
address, and receivers leave the copies empty.

    get mux shared_components     1 (read-only), so the manager can tell the running mux does this

The patches apply to ODR-DabMux 5.5.0, 5.5.1 and the `next` branch. The builder tries newer releases too
(with a 3-way merge when needed). When a patch doesn't fit, nothing is changed, and the manager
keeps restarting odr-dabmux for structural changes as before.

To apply it by hand:

    git clone --branch v5.5.1 https://github.com/Opendigitalradio/ODR-DabMux.git
    cd ODR-DabMux && git apply /opt/odr-mux-manager/src/packaging/dabmux/0001-live-reconfiguration.patch
    ./bootstrap.sh && ./configure <your usual options> && make
