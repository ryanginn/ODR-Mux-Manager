"""Talk to odr-dabmux's remote control, and work out which changes can go on air without a restart.

odr-dabmux exposes a small remote control (``remotecontrol { telnetport N; zmqendpoint tcp://lo:M }``)
with which some parameters can be changed while it runs:

* every service: ``label`` ("label,short"), ``pty`` and ``ptysd`` (static/dynamic)
* every component: ``label``
* ``mux reload_linking 1`` re-reads the linking, frequency_information and other-services sections
  of the config file

:func:`live_plan` compares the live and draft configs. When only those things changed, Apply writes
the file and sends the matching commands instead of restarting the multiplexer.

Builds of odr-dabmux that support full reconfiguration (``mux reconfigure``) and per-service
``active`` are detected at run time with :meth:`RemoteControl.features`.
"""
from __future__ import annotations

import copy
import socket
from typing import Dict, List, Optional

from .infofile import parse_int, split_uri

# what can change on a service / component without a restart
SERVICE_LIVE_KEYS = ('label', 'shortlabel', 'pty', 'pty-sd')
COMPONENT_LIVE_KEYS = ('label', 'shortlabel')
RELOADABLE_SECTIONS = ('linking', 'frequency_information', 'other-services')


class RCError(RuntimeError):
    pass


def _local_host(host: str) -> str:
    # dabmux binds zmq to an interface (tcp://lo:N, tcp://*:N): connect to it on the loopback
    host = (host or '').strip('[]')
    if host in ('', '*', 'lo', '0.0.0.0', 'localhost', '::'):
        return '127.0.0.1'
    return host


class RemoteControl:
    """Minimal client for the odr-dabmux remote control. ZeroMQ when available, telnet otherwise."""

    def __init__(self, telnet_port: Optional[int] = None, zmq_endpoint: Optional[str] = None, timeout: float = 3.0):
        self.telnet_port = telnet_port
        self.zmq_endpoint = zmq_endpoint
        self.timeout = timeout

    @classmethod
    def from_project(cls, project, cfg: Optional[dict] = None) -> Optional['RemoteControl']:
        cfg = cfg or {}
        override = cfg.get('dabmux_rc')
        if override:
            if str(override).isdigit():
                return cls(telnet_port=int(override))
            return cls(zmq_endpoint=str(override))
        tp = parse_int(project.mux.get('remotecontrol.telnetport'), 0) or None
        ze = project.mux.get('remotecontrol.zmqendpoint')
        if ze:
            d = split_uri(ze)
            ze = f"tcp://{_local_host(d['host'])}:{d['port']}" if d and d['port'] else None
        if not tp and not ze:
            return None
        return cls(telnet_port=tp, zmq_endpoint=ze)

    @property
    def available(self) -> bool:
        return bool(self.telnet_port or self.zmq_endpoint)

    def describe(self) -> str:
        if self.zmq_endpoint and _have_zmq():
            return self.zmq_endpoint
        return f'telnet 127.0.0.1:{self.telnet_port}' if self.telnet_port else (self.zmq_endpoint or 'none')

    # ------------------------------------------------------------------ transport
    def _zmq(self, parts: List[str]) -> List[str]:
        import zmq
        ctx = zmq.Context.instance()
        s = ctx.socket(zmq.REQ)
        s.setsockopt(zmq.LINGER, 0)
        s.setsockopt(zmq.RCVTIMEO, int(self.timeout * 1000))
        s.setsockopt(zmq.SNDTIMEO, int(self.timeout * 1000))
        try:
            s.connect(self.zmq_endpoint)
            s.send_multipart([p.encode('utf-8') for p in parts])
            try:
                reply = s.recv_multipart()
            except zmq.Again:
                raise RCError(f'odr-dabmux remote control at {self.zmq_endpoint} did not answer')
        finally:
            s.close()
        out = [r.decode('utf-8', 'replace') for r in reply]
        if out and out[0] == 'fail':
            raise RCError(out[1] if len(out) > 1 else 'command failed')
        return out

    def _telnet(self, lines: List[str]) -> List[str]:
        """Send each line, return each reply. The telnet server handles one client at a time."""
        replies = []
        try:
            with socket.create_connection(('127.0.0.1', self.telnet_port), timeout=self.timeout) as s:
                s.settimeout(self.timeout)
                buf = b''

                def until_prompt():
                    nonlocal buf
                    while b'> ' not in buf:
                        chunk = s.recv(65536)
                        if not chunk:
                            raise RCError('odr-dabmux closed the remote control connection')
                        buf += chunk
                    head, _, buf = buf.partition(b'> ')
                    return head.decode('utf-8', 'replace')

                until_prompt()          # welcome banner
                for line in lines:
                    s.sendall(line.encode('utf-8') + b'\n')
                    replies.append(until_prompt().strip())
                try:
                    s.sendall(b'quit\n')
                except OSError:
                    pass
        except (OSError, socket.timeout) as e:
            raise RCError(f'cannot reach the odr-dabmux remote control on port {self.telnet_port}: {e}')
        return replies

    def _use_zmq(self) -> bool:
        return bool(self.zmq_endpoint and _have_zmq())

    # ------------------------------------------------------------------ commands
    def set(self, module: str, param: str, value) -> None:
        self.set_many([(module, param, value)])

    def set_many(self, cmds) -> List[str]:
        """Run several ``set`` commands. Raises RCError on the first one that fails."""
        cmds = [(m, p, str(v)) for m, p, v in cmds]
        for m, p, v in cmds:
            if ' ' in m or ' ' in p or '\n' in v:
                raise RCError(f'cannot send {m} {p} over the remote control')
        if self._use_zmq():
            for m, p, v in cmds:
                self._zmq(['set', m, p, v])
            return ['ok'] * len(cmds)
        if not self.telnet_port:
            raise RCError('odr-dabmux has no remote control configured')
        replies = self._telnet([f'set {m} {p} {v}' for m, p, v in cmds])
        for (m, p, v), r in zip(cmds, replies):
            if r != 'ok':
                raise RCError(f'set {m} {p}: {r}')
        return replies

    def get(self, module: str, param: str) -> str:
        if self._use_zmq():
            return self._zmq(['get', module, param])[0]
        return self._telnet([f'get {module} {param}'])[0]

    def modules(self) -> Dict[str, List[str]]:
        """{module: [parameter, ...]} as reported by the running multiplexer."""
        out: Dict[str, List[str]] = {}
        if self._use_zmq():
            import json
            for part in self._zmq(['list']):
                try:
                    d = json.loads(part)
                except ValueError:
                    continue
                out[d.get('name')] = list((d.get('params') or {}).keys())
            return out
        text = self._telnet(['list'])[0]
        cur = None
        for line in text.splitlines():
            if not line.strip():
                continue
            if line.startswith('\t') or line.startswith(' '):
                if cur is not None:
                    out[cur].append(line.strip().split(' : ')[0])
            else:
                cur = line.strip()
                out[cur] = []
        return out

    def features(self) -> dict:
        """Which live features the running odr-dabmux has."""
        mods = self.modules()
        mux = mods.get('mux', [])
        svc_params = set()
        for name, params in mods.items():
            if 'pty' in params:
                svc_params |= set(params)
        return {'reload_linking': 'reload_linking' in mux, 'reconfigure': 'reconfigure' in mux,
                'layout': 'layout' in mux, 'shared_components': 'shared_components' in mux,
                'service_active': 'active' in svc_params, 'modules': sorted(mods)}

    def layout(self) -> dict:
        """{subchannel uid: (start, size)} on air, from a patched odr-dabmux ("get mux layout")."""
        out = {}
        for item in self.get('mux', 'layout').split():
            uid, _, rest = item.partition(':')
            start, _, size = rest.partition(':')
            try:
                out[uid] = (int(start), int(size))
            except ValueError:
                continue
        return out


def _have_zmq() -> bool:
    try:
        import zmq  # noqa: F401
        return True
    except ImportError:
        return False


# ---------------------------------------------------------------------- planning
def _strip(tree: dict) -> dict:
    t = copy.deepcopy(tree)
    for k in RELOADABLE_SECTIONS:
        t.pop(k, None)
    for sec, keys in (('services', SERVICE_LIVE_KEYS), ('components', COMPONENT_LIVE_KEYS)):
        for node in (t.get(sec) or {}).values() if isinstance(t.get(sec), dict) else []:
            if isinstance(node, dict):
                for k in keys:
                    node.pop(k, None)
    return t


def _label_value(node) -> Optional[str]:
    label = node.get('label', '') or ''
    short = node.get('shortlabel')
    if short is None:
        short = label[:8]
    if ',' in label or ',' in short:
        return None
    return f'{label},{short}'


def _diff_keys(a: dict, b: dict) -> List[str]:
    out = []
    for k in sorted(set(a) | set(b), key=str):
        if a.get(k) != b.get(k):
            out.append(k)
    return out


def live_plan(live, draft, sups_changed: bool = False, fs_ops: bool = False) -> dict:
    """Can draft replace live without restarting odr-dabmux?

    Returns ``{'live': bool, 'commands': [(module, param, value), ...], 'changes': [...], 'why': str}``.
    ``commands`` are to be sent after the new file is written.
    """
    if sups_changed or fs_ops:
        return {'live': False, 'commands': [], 'changes': [],
                'why': 'encoders or folders change too, so processes restart'}
    lt, dt = live.mux.root.to_dict(), draft.mux.root.to_dict()
    ls, ds = _strip(lt), _strip(dt)
    if ls != ds:
        diff = _diff_keys(ls, ds)
        detail = []
        for sec in diff:
            a, b = ls.get(sec), ds.get(sec)
            if isinstance(a, dict) and isinstance(b, dict):
                sub = _diff_keys(a, b)
                detail.append(f"{sec} ({', '.join(sub[:4])}{'…' if len(sub) > 4 else ''})")
            else:
                detail.append(sec)
        return {'live': False, 'commands': [], 'changes': [],
                'why': 'changed: ' + ', '.join(detail)}
    cmds, changes = [], []
    for sec, keys in (('services', SERVICE_LIVE_KEYS), ('components', COMPONENT_LIVE_KEYS)):
        a_sec, b_sec = lt.get(sec) or {}, dt.get(sec) or {}
        if not isinstance(b_sec, dict):
            continue
        for uid, node in b_sec.items():
            old = a_sec.get(uid) if isinstance(a_sec, dict) else None
            if not isinstance(node, dict) or not isinstance(old, dict):
                continue
            if any(old.get(k) != node.get(k) for k in ('label', 'shortlabel')):
                v = _label_value(node)
                if v is None:
                    return {'live': False, 'commands': [], 'changes': [],
                            'why': f'the label of {uid} contains a comma, which the remote control cannot send'}
                cmds.append((uid, 'label', v))
                changes.append(f'{uid}: label "{v.split(",")[0]}"')
            if sec == 'services':
                if old.get('pty') != node.get('pty'):
                    cmds.append((uid, 'pty', parse_int(node.get('pty'), 0)))
                    changes.append(f'{uid}: PTY {parse_int(node.get("pty"), 0)}')
                if old.get('pty-sd') != node.get('pty-sd'):
                    cmds.append((uid, 'ptysd', node.get('pty-sd') or 'dynamic'))
                    changes.append(f'{uid}: PTY {node.get("pty-sd") or "dynamic"}')
    if any(lt.get(k) != dt.get(k) for k in RELOADABLE_SECTIONS):
        cmds.append(('mux', 'reload_linking', 1))
        changes.append('linking / frequency information / other services reloaded')
    return {'live': True, 'commands': cmds, 'changes': changes, 'why': ''}


# sections a patched odr-dabmux cannot take over with "reconfigure"
RESTART_SECTIONS = ('general', 'outputs', 'remotecontrol')
RESTART_ENSEMBLE_KEYS = ('id', 'ecc')


def reconfigure_check(live, draft) -> tuple:
    """(True, '') when a patched odr-dabmux can switch to draft with 'set mux reconfigure 1'."""
    lt, dt = live.mux.root.to_dict(), draft.mux.root.to_dict()
    for k in RESTART_SECTIONS:
        if lt.get(k) != dt.get(k):
            return False, f'the {k} section changed'
    le, de = lt.get('ensemble') or {}, dt.get('ensemble') or {}
    for k in RESTART_ENSEMBLE_KEYS:
        if isinstance(le, dict) and isinstance(de, dict) and parse_int(le.get(k)) != parse_int(de.get(k)):
            return False, f'the ensemble {k.upper()} changed'
    return True, ''


def wait_reconfigure(rc: 'RemoteControl', timeout: float = 20.0) -> str:
    """Ask for a reconfiguration and wait for the result: ok | rejected: … | failed: …

    A change to the subchannels or services is announced in the FIC about 6 s before odr-dabmux
    switches, so "pending" lasts that long."""
    import time
    rc.set('mux', 'reconfigure', 1)
    end = time.time() + timeout
    st = 'pending'
    while time.time() < end:
        time.sleep(0.2)
        try:
            st = rc.get('mux', 'reconfigure').strip()
        except RCError as e:
            # a failed switch makes odr-dabmux exit: the remote control goes away with it
            return f'failed: {e}'
        if st != 'pending':
            return st
    return 'failed: no answer within %d seconds' % timeout
