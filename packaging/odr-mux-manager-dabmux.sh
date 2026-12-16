#!/usr/bin/env bash
# Builds odr-dabmux with the manager's patches (live reconfiguration), keeping the options the
# installed odr-dabmux was built with, and switches the system over to it.
#
#   sudo odr-mux-manager-dabmux status      what is installed, how it was built, what is available
#   sudo odr-mux-manager-dabmux build       same version as installed + patches, test it, activate it
#   sudo odr-mux-manager-dabmux latest      newest odr-dabmux release + patches, test it, activate it
#   sudo odr-mux-manager-dabmux rollback    go back to the odr-dabmux that was there before
#   sudo odr-mux-manager-dabmux auto        build unless it is already done (or turned off in
#                                           /etc/odr-mux-manager/dabmux.conf: AUTO=no); run by install.sh
#
# Activating only replaces the program file (the old one is kept as <path>.stock). A running
# multiplexer keeps running the old program until it is next restarted, so this never takes
# anything off air by itself.
#
# Run by the root-side updater when the web UI asks (Settings -> odr-dabmux), and by install.sh.
set -uo pipefail

APP=odr-mux-manager
PREFIX=${MM_PREFIX:-/opt/$APP}
OUT=${MM_OUT:-/var/lib/$APP-update}
CONF=${MM_CONF:-/etc/$APP/config.json}
WORK=${MM_WORK:-/var/cache/$APP/dabmux-build}
PATCHES=${MM_PATCHES:-$PREFIX/src/packaging/dabmux}
UPSTREAM=${MM_UPSTREAM:-https://github.com/Opendigitalradio/ODR-DabMux.git}
MANAGER=${MM_MANAGER:-/usr/local/bin/$APP}
STATUS=$OUT/dabmux.json
LOG=$OUT/dabmux-build.log
action=${1:-status}

umask 022
mkdir -p "$OUT" "$WORK"

# ---------------------------------------------------------------- helpers
json_status() { # state message [extra json object]
    local extra=${3:-}
    [ -n "$extra" ] || extra='{}'
    python3 - "$STATUS" "$1" "$2" "$extra" <<'EOF'
import json, os, sys, time
path, state, message, extra = sys.argv[1:5]
old = {}
try:
    old = json.load(open(path))
except Exception:
    pass
old.update(json.loads(extra))
old.update(state=state, message=message, updated_at=time.time())
tmp = path + '.tmp'
json.dump(old, open(tmp, 'w'))
os.chmod(tmp, 0o644)
os.replace(tmp, path)
EOF
}
fail() { json_status error "$1"; echo "error: $1" >&2; exit 1; }
log() { echo "$*" >>"$LOG"; }

# the odr-dabmux the system runs: tool_paths in the manager config, else the one on PATH
target_bin() {
    local p=""
    [ -f "$CONF" ] && p=$(python3 -c "import json,sys; print((json.load(open(sys.argv[1])).get('tool_paths') or {}).get('odr-dabmux') or '')" "$CONF" 2>/dev/null)
    [ -z "$p" ] && p=$(command -v odr-dabmux 2>/dev/null)
    [ -z "$p" ] && for c in /usr/local/bin/odr-dabmux /usr/bin/odr-dabmux; do [ -e "$c" ] && p=$c && break; done
    echo "$p"
}

version_of() { "$1" --version 2>&1 | grep -oE 'v[0-9]+\.[0-9]+\.[0-9]+' | head -n1; }

# configure options of a build: from its config.log when the source folder is still around,
# otherwise worked out from what the program says it supports
build_flags() {
    local bin="$1" ver="$2" f line
    for f in $(find /root /home /usr/local/src /usr/src /opt /srv -maxdepth 4 -name config.log -path '*DabMux*' 2>/dev/null); do
        grep -q "ODR-DabMux.*${ver#v}" "$f" 2>/dev/null || continue
        line=$(sed -n 's/^  \$ \.\/configure\(.*\)$/\1/p' "$f" | head -n1)
        echo "config.log:$f"
        # keep everything but where it installs to, quoted as configure got it
        # (e.g. 'CXXFLAGS=-O2 -g' stays one option)
        python3 -c 'import shlex, sys
print(shlex.join(a for a in shlex.split(sys.argv[1]) if a and not a.startswith("--prefix")))' "$line" 2>/dev/null || echo
        return
    done
    echo "detected"
    local outs flags=""
    outs=$("$bin" -h 2>&1 | sed -n 's/^Outputs supported: *//p' | head -n1)
    for o in file fifo udp tcp simul; do
        echo " $outs " | grep -q " $o " || flags="$flags --disable-output-$o"
    done
    echo " $outs " | grep -q " raw " && flags="$flags --enable-output-raw"
    echo "$flags"
}

patch_id() { cat "$PATCHES"/*.patch 2>/dev/null | sha256sum | cut -c1-8; }

status() {
    local bin ver real stock flags src active=""
    bin=$(target_bin)
    [ -n "$bin" ] || { json_status idle "odr-dabmux is not installed" '{"installed":null}'; return; }
    real=$(readlink -f "$bin")
    ver=$(version_of "$bin")
    stock=""
    [ -e "$bin.stock" ] && stock="$bin.stock"
    case "$real" in "$PREFIX"/dabmux/*) active=$(basename "$(dirname "$real")") ;; esac
    { read -r src; read -r flags; } < <(build_flags "${stock:-$bin}" "$ver")
    local latest
    latest=$(timeout 30 git ls-remote --tags "$UPSTREAM" 2>/dev/null | grep -oE 'refs/tags/v[0-9]+\.[0-9]+\.[0-9]+$' | sed 's#refs/tags/##' | sort -V | tail -n1)
    local built
    built=$(ls -1 "$PREFIX/dabmux" 2>/dev/null | tr '\n' ' ')
    json_status "${2:-idle}" "${3:-}" "$(python3 -c '
import json, sys
k = ["path", "version", "patched", "stock", "flags_source", "flags", "latest", "patch_id", "builds"]
v = sys.argv[1:]
d = dict(zip(k, v))
d["patched"] = d["patched"] or None
d["stock"] = d["stock"] or None
d["builds"] = d["builds"].split()
print(json.dumps({"installed": d}))' "$bin" "$ver" "$active" "$stock" "$src" "$flags" "$latest" "$(patch_id)" "$built")"
}

# ---------------------------------------------------------------- build
build() { # version
    local want="$1" bin ver flags src
    bin=$(target_bin)
    [ -n "$bin" ] || fail "odr-dabmux is not installed: install it first (the manager keeps its build options)."
    ver=$(version_of "${bin}")
    [ -e "$bin.stock" ] && ver=$(version_of "$bin.stock")
    [ -n "$want" ] || want="$ver"
    [ -n "$want" ] || fail "cannot tell which odr-dabmux version is installed"
    { read -r src; read -r flags; } < <(build_flags "$([ -e "$bin.stock" ] && echo "$bin.stock" || echo "$bin")" "$ver")
    local id="${want}-mm$(patch_id)"
    local dest="$PREFIX/dabmux/$id"
    : >"$LOG"
    log "odr-dabmux $want with patches $(ls "$PATCHES"/*.patch | xargs -n1 basename | tr '\n' ' ')"
    log "configure options ($src): $flags"
    json_status running "Downloading odr-dabmux $want…" "{\"building\":\"$id\"}"

    if command -v apt-get >/dev/null && [ "${MM_NO_APT:-0}" != 1 ]; then
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git build-essential automake autoconf libtool \
            pkg-config libzmq3-dev libcurl4-openssl-dev libboost-system-dev >>"$LOG" 2>&1 || log "apt-get failed; trying with what is installed"
    fi
    rm -rf "$WORK/src"
    git -c advice.detachedHead=false clone -q --depth 1 --branch "$want" "$UPSTREAM" "$WORK/src" >>"$LOG" 2>&1 \
        || fail "Could not download odr-dabmux $want (see $LOG)."
    cd "$WORK/src" || fail "no source folder"
    json_status running "Applying the patches to $want…"
    for p in "$PATCHES"/*.patch; do
        if git apply --check "$p" >>"$LOG" 2>&1; then git apply "$p" >>"$LOG" 2>&1
        elif git apply --3way "$p" >>"$LOG" 2>&1; then log "$(basename "$p"): applied with 3-way merge"
        else fail "The patch $(basename "$p") does not fit odr-dabmux $want yet. Nothing was changed; the manager works with the installed odr-dabmux (restarting it for big changes)."
        fi
    done
    json_status running "Building odr-dabmux $want (a few minutes)…"
    # $flags is shell-quoted: split it the way the shell would ("CXXFLAGS=-O2 -g" is one option)
    local -a cfg_args=()
    eval "cfg_args=($flags)" || fail "could not read the configure options: $flags"
    { ./bootstrap.sh && ./configure "${cfg_args[@]}" && make -j"$(nproc)"; } >>"$LOG" 2>&1 \
        || fail "Building odr-dabmux $want failed (see $LOG). Nothing was changed."
    [ -x ./odr-dabmux ] || fail "the build made no odr-dabmux program"
    mkdir -p "$dest"
    install -m 755 ./odr-dabmux "$dest/odr-dabmux"
    printf '%s\n' "$want" "$flags" >"$dest/BUILD"
    log "installed $dest/odr-dabmux"

    json_status running "Testing the new odr-dabmux with your mux config…"
    if [ -x "$MANAGER" ]; then
        "$MANAGER" precheck-dabmux "$dest/odr-dabmux" >>"$LOG" 2>&1 \
            || fail "The new odr-dabmux did not accept your current mux config (see $LOG). It was not activated."
    fi
    local help
    help=$("$dest/odr-dabmux" -h 2>&1 || true)     # -h exits with 1
    case "$help" in *"Outputs supported"*) ;; *) fail "the new odr-dabmux does not run" ;; esac
    [ "${NO_ACTIVATE:-0}" = 1 ] && { status idle "Built $id (not activated)."; return; }
    activate "$dest/odr-dabmux" "$id"
}

activate() { # new_binary id
    local bin new="$1" id="$2"
    bin=$(target_bin)
    [ -n "$bin" ] || fail "no odr-dabmux to replace"
    if [ ! -e "$bin.stock" ]; then
        # first time: keep the original program next to it
        [ -L "$bin" ] && cp -P "$bin" "$bin.stock" || mv "$bin" "$bin.stock"
    fi
    ln -sfn "$new" "$bin.new" && mv -Tf "$bin.new" "$bin" || fail "could not replace $bin"
    log "activated $id at $bin (original kept as $bin.stock)"
    status idle "odr-dabmux $id is installed. It is used from the next start of the multiplexer; the running one is not touched."
}

rollback() {
    local bin
    bin=$(target_bin)
    [ -n "$bin" ] && [ -e "$bin.stock" ] || fail "There is no earlier odr-dabmux to go back to."
    rm -f "$bin" && mv "$bin.stock" "$bin" || fail "could not restore $bin.stock"
    status idle "Back to the original odr-dabmux. It is used from the next start of the multiplexer."
}

case "$action" in
    status) status ;;
    build) build "" ;;
    latest)
        v=$(timeout 30 git ls-remote --tags "$UPSTREAM" 2>/dev/null | grep -oE 'refs/tags/v[0-9]+\.[0-9]+\.[0-9]+$' | sed 's#refs/tags/##' | sort -V | tail -n1)
        [ -n "$v" ] || fail "Could not find the latest odr-dabmux release."
        build "$v" ;;
    rollback) rollback ;;
    auto)
        if grep -qs '^AUTO=no' "$(dirname "$CONF")/dabmux.conf"; then status idle "Automatic patching is turned off."; exit 0; fi
        bin=$(target_bin)
        [ -n "$bin" ] || { status idle "odr-dabmux is not installed."; exit 0; }
        real=$(readlink -f "$bin")
        case "$real" in
            "$PREFIX"/dabmux/*-mm"$(patch_id)"/*) status idle "odr-dabmux is already patched." ;;
            *) build "" ;;
        esac ;;
    *) echo "usage: $0 status|build|latest|rollback|auto" >&2; exit 2 ;;
esac
