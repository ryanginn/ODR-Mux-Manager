"""How long a slide takes to cross a station's PAD, worked out from the encoder settings.

A receiver shows a slide when its last byte arrives, so a 20 kB slide on a 96 kbps service takes
around 20 s to appear. The manager hands a song's slide to odr-padenc that long before the song
reaches DAB air:

    frames/s       AAC-LC: rate / 960;  HE-AAC (v1, v2): half that;  MP2: rate / 1152
    X-PAD / frame  PAD length - 4 (F-PAD and contents indicator); a 6-byte short X-PAD carries 3
    slide bytes/s  X-PAD x frames/s, minus the DLS label resent every --label-ins ms;
                   slides always keep at least 20 % of the X-PAD
    time on air    (bytes x 1024 / 1013 + 120) / slide bytes/s   (MOT segments in 1 kB data groups)
    lead           time on air + 1 s
"""
from __future__ import annotations

import math
from typing import Optional

SLACK = 1.0


def frames_per_second(codec: Optional[str], rate: Optional[int]) -> float:
    rate = rate or 48000
    if codec == 'mp2':
        return rate / 1152
    fps = rate / 960
    return fps / 2 if codec in ('he', 'hev2', 'sbr', 'ps') else fps


def xpad_bytes(pad: Optional[int]) -> int:
    pad = int(pad or 0)
    if pad <= 0:
        return 0
    if pad <= 6:
        return 3
    return max(0, pad - 4)


def label_bytes(chars: int, tags: int = 2) -> int:
    """One DLS label on the PAD: 16-character segments of 2-byte prefix + text + 2-byte CRC,
    plus a DL Plus command (2 + 1 + 3 per tag + 2)."""
    seg = max(1, math.ceil(chars / 16))
    return chars + seg * 4 + (5 + 3 * tags if tags else 0)


class Timing:
    def __init__(self, codec: Optional[str], rate: Optional[int], pad: Optional[int],
                 label_ins_ms: Optional[int] = None, label_chars: int = 64, dls: bool = True):
        self.codec, self.rate, self.pad = codec, rate, pad
        self.fps = frames_per_second(codec, rate)
        self.xpad = xpad_bytes(pad)
        raw = self.xpad * self.fps
        dls_bps = label_bytes(label_chars) / ((label_ins_ms or 1200) / 1000) if dls else 0
        self.bytes_per_second = max(raw * 0.2, raw - dls_bps)
        self.label_seconds = label_bytes(label_chars) / raw if raw else 0

    @classmethod
    def for_encoder(cls, enc: dict, label_ins: Optional[int] = None) -> 'Timing':
        return cls(enc.get('codec'), enc.get('rate'), enc.get('pad'), label_ins)

    def ok(self) -> bool:
        return self.bytes_per_second > 0

    def on_air(self, size: int) -> float:
        """Seconds a slide of ``size`` bytes takes to cross the PAD."""
        if not self.ok():
            return 0.0
        return (size * 1024 / 1013 + 120) / self.bytes_per_second

    def lead(self, size: int) -> float:
        return self.on_air(size) + SLACK

    def dls_lead(self) -> float:
        """A label's own time on air plus an average wait for half a slide data group."""
        if not self.ok():
            return 0.0
        return self.label_seconds + 512 / max(1.0, self.xpad * self.fps)

    def describe(self) -> dict:
        return {'codec': self.codec, 'rate': self.rate, 'pad': self.pad, 'frames_per_second': round(self.fps, 2),
                'xpad': self.xpad, 'slide_bytes_per_second': round(self.bytes_per_second),
                'example_20k': round(self.lead(20480), 1) if self.ok() else None}
