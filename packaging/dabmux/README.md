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

It applies to ODR-DabMux 5.5.0, 5.5.1 and the `next` branch. The builder tries newer releases too
(with a 3-way merge when needed). When a patch doesn't fit, nothing is changed, and the manager
keeps restarting odr-dabmux for structural changes as before.

To apply it by hand:

    git clone --branch v5.5.1 https://github.com/Opendigitalradio/ODR-DabMux.git
    cd ODR-DabMux && git apply /opt/odr-mux-manager/src/packaging/dabmux/0001-live-reconfiguration.patch
    ./bootstrap.sh && ./configure <your usual options> && make
