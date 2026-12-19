"""HLS playlist parsing, segment decryption and ad detection."""
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')

# Segment URL patterns that are ads/filler inserted by server-side ad insertion.
AD_URL_PATTERNS = [
    r"dai\.google\.com/linear/pods/",
    r"\.googlevideo\.com/",
    r"/Promo_Pool",
]
# Tags that mark the start / end of an ad break.
CUE_OUT_RE = re.compile(r"^#EXT-X-(CUE-OUT|CUE-OUT-CONT|SCTE35-OUT)|^#EXT-X-DATERANGE:.*SCTE35-OUT", re.I)
CUE_IN_RE = re.compile(r"^#EXT-X-(CUE-IN|SCTE35-IN)", re.I)


def attrs(line):
    s = line.split(":", 1)[1] if ":" in line else ""
    return {k: v.strip('"') for k, v in ATTR_RE.findall(s)}


@dataclass
class Variant:
    bandwidth: int
    url: str
    a: dict


@dataclass
class Master:
    variants: list
    media: list  # attrs dicts of EXT-X-MEDIA


def parse_master(text, base):
    lines = [l.strip() for l in text.splitlines()]
    variants, media = [], []
    for i, l in enumerate(lines):
        if l.startswith("#EXT-X-STREAM-INF"):
            a = attrs(l)
            j = i + 1
            while j < len(lines) and (not lines[j] or lines[j].startswith("#")):
                j += 1
            if j < len(lines):
                variants.append(Variant(int(a.get("BANDWIDTH", 0)), urljoin(base, lines[j]), a))
        elif l.startswith("#EXT-X-MEDIA:"):
            media.append(attrs(l))
    return Master(variants, media)


@dataclass
class Segment:
    seq: int
    url: str
    duration: float
    key: tuple = None  # (method, uri, iv bytes or None)
    disc: bool = False
    cue_out: bool = False
    cue_in: bool = False
    map: str = None


@dataclass
class Media:
    target: float
    seq: int
    segments: list = field(default_factory=list)
    endlist: bool = False
    has_map: bool = False
    methods: set = field(default_factory=set)


def parse_media(text, base):
    m = Media(target=6, seq=0)
    seq = None
    key = None
    disc = cue_out = cue_in = False
    dur = None
    cur_map = None
    for l in (x.strip() for x in text.splitlines()):
        if not l:
            continue
        if l.startswith("#EXT-X-TARGETDURATION:"):
            m.target = float(l.split(":")[1])
        elif l.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = m.seq = int(l.split(":")[1])
        elif l.startswith("#EXT-X-KEY"):
            a = attrs(l)
            meth = a.get("METHOD", "NONE")
            m.methods.add(meth)
            if meth == "NONE":
                key = None
            else:
                iv = a.get("IV")
                key = (meth, urljoin(base, a.get("URI", "")),
                       bytes.fromhex(iv[2:].rjust(32, "0")) if iv else None)
        elif l.startswith("#EXT-X-MAP"):
            m.has_map = True
            cur_map = urljoin(base, attrs(l).get("URI", ""))
        elif l.startswith("#EXT-X-DISCONTINUITY") and not l.startswith("#EXT-X-DISCONTINUITY-SEQUENCE"):
            disc = True
        elif CUE_OUT_RE.match(l):
            cue_out = True
        elif CUE_IN_RE.match(l):
            cue_in = True
        elif l.startswith("#EXTINF:"):
            dur = float(l[8:].split(",")[0])
        elif l.startswith("#EXT-X-ENDLIST"):
            m.endlist = True
        elif not l.startswith("#"):
            if seq is None:
                seq = 0
            m.segments.append(Segment(seq, urljoin(base, l), dur or m.target, key, disc, cue_out, cue_in, cur_map))
            seq += 1
            disc = cue_out = cue_in = False
            dur = None
    return m


def decrypt(data, key_bytes, iv, seq):
    if iv is None:
        iv = seq.to_bytes(16, "big")
    d = Cipher(algorithms.AES(key_bytes), modes.CBC(iv)).decryptor()
    out = d.update(data) + d.finalize()
    pad = out[-1] if out else 0
    if 1 <= pad <= 16 and out[-pad:] == bytes([pad]) * pad:
        out = out[:-pad]
    return out


class AdTracker:
    """Decides per segment whether it belongs to an ad break."""

    MAX_CUE_SECONDS = 300  # never trust a cue-out longer than this (missing CUE-IN)

    def __init__(self, extra_patterns=()):
        self.res = [re.compile(p, re.I) for p in list(AD_URL_PATTERNS) + list(extra_patterns)]
        self.in_cue = False
        self.cue_elapsed = 0.0

    def is_ad(self, seg):
        if seg.cue_in:
            self.in_cue = False
        if seg.cue_out and not self.in_cue:
            self.in_cue, self.cue_elapsed = True, 0.0
        if self.in_cue:
            self.cue_elapsed += seg.duration
            if self.cue_elapsed > self.MAX_CUE_SECONDS:
                self.in_cue = False
        by_url = any(r.search(seg.url) for r in self.res)
        return by_url or self.in_cue
