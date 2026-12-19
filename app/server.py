"""hls-normaliser: sits between an IPTV M3U and Jellyfin.

GET /playlist.m3u        upstream M3U; channels with server-side ad insertion are rewritten
                         to /ch/<id>.m3u8, everything else keeps its original URL (direct).
GET /ch/<id>.m3u8        that channel as a clean live HLS playlist: stable PIDs, continuous
                         timestamps, ad breaks replaced by a channel-logo slate.
GET /seg/<id>/<n>.ts     one segment of that playlist.
                         Channels without server-side ads also get /ch/<id>.m3u8, as a pass-through
                         of the source playlist (segments still come from the source) so every
                         live stream passes here and leftover ones can be cut off.
GET /pt/<id>/<token>.m3u8  nested playlist (variant / audio rendition) of a pass-through channel.
GET /ch/<id>.ts          the same output as one continuous MPEG-TS stream (testing only).
GET /status              JSON: channel classification, active streams, recent ad breaks.
"""
import asyncio
import base64
import json
import math
import os
from collections import deque
import re
import time
import hashlib
import hmac
import uuid
from urllib.parse import quote, unquote, urljoin

import aiohttp
from aiohttp import web

from hls import AdTracker, decrypt, parse_master, parse_media
from tsmux import Demux, Muxer, adts_info

UPSTREAM_M3U = os.environ.get("UPSTREAM_M3U", "https://i.mjh.nz/au/Sydney/raw-tv.m3u8")
PORT = int(os.environ.get("PORT", "8555"))
DATA = os.environ.get("DATA_DIR", "/data")
SLATE = os.environ.get("SLATE", "1") == "1"
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE", re.sub(r"ffmpeg(\.exe)?$", r"ffprobe\1", FFMPEG))
FONT = os.environ.get("FONT", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
SLATE_TEXT = os.environ.get("SLATE_TEXT", "Ad break in progress")
ERROR_RETRY = 3600
FORCE_DIRECT = {x for x in os.environ.get("FORCE_DIRECT", "").split(",") if x}
FORCE_PROXY = {x for x in os.environ.get("FORCE_PROXY", "").split(",") if x}
EXTRA_AD_PATTERN = os.environ.get("EXTRA_AD_PATTERN", "")
# Orphan cleanup: every live stream goes through this proxy; streams Jellyfin no longer accounts
# for (no playback session, no recording) are refused, so a leftover ffmpeg stops by itself.
JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "").rstrip("/")
JELLYFIN_API_KEY = os.environ.get("JELLYFIN_API_KEY", "")
ORPHAN_CHECK_SECONDS = int(os.environ.get("ORPHAN_CHECK_SECONDS", "60"))
ORPHAN_STRIKES = int(os.environ.get("ORPHAN_STRIKES", "3"))
DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
# hosts that indicate server-side ad insertion somewhere in the redirect chain / segments
SSAI_RE = re.compile(r"dai\.google\.com|yospace\.com|mediatailor|serverside\.ai|/Promo_Pool", re.I)

os.makedirs(os.path.join(DATA, "logos"), exist_ok=True)
os.makedirs(os.path.join(DATA, "slates"), exist_ok=True)


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def log_failure(operation, error):
    # Exception strings and request URLs can contain upstream credentials.
    status = getattr(error, "status", None)
    log(f"{operation} failed: {type(error).__name__}"
        + (f" (HTTP {status})" if isinstance(status, int) else ""))


def upstream_error(operation, error):
    log_failure(operation, error)
    if isinstance(error, asyncio.TimeoutError):
        return web.HTTPGatewayTimeout(text=f"Upstream {operation} timed out. Retry shortly.")
    return web.HTTPBadGateway(text=f"Upstream {operation} unavailable. Retry shortly.")


# ---------------------------------------------------------------- playlist

class Channel:
    def __init__(self, extinf, opts, url):
        self.extinf, self.opts, self.url = extinf, opts, url
        a = dict(re.findall(r'([\w-]+)="([^"]*)"', extinf))
        self.id = a.get("tvg-id") or a.get("channel-id") or re.sub(r"\W+", "-", url)[-60:]
        self.logo = a.get("tvg-logo")
        self.name = extinf.rsplit(",", 1)[-1].strip()
        self.headers = {"User-Agent": DEFAULT_UA}
        for o in opts:
            if o.startswith("#EXTVLCOPT:http-user-agent="):
                self.headers["User-Agent"] = o.split("=", 1)[1]
            elif o.startswith("#EXTVLCOPT:http-referrer=") and o.split("=", 1)[1]:
                self.headers["Referer"] = o.split("=", 1)[1]


def parse_m3u(text):
    header, chans = "#EXTM3U", []
    extinf, opts = None, []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#EXTM3U"):
            header = s
        elif s.startswith("#EXTINF"):
            extinf, opts = s, []
        elif s.startswith("#") and extinf:
            opts.append(s)
        elif s and extinf:
            chans.append(Channel(extinf, opts, s))
            extinf, opts = None, []
    return header, chans


class Catalog:
    def __init__(self):
        self.header = "#EXTM3U"
        self.channels = {}
        self.order = []
        self.fetched = 0
        self.classes = self._load()
        self.lock = asyncio.Lock()
        self.classifying = None

    def _load(self):
        try:
            return json.load(open(os.path.join(DATA, "classify.json")))
        except Exception:
            return {}

    def _save(self):
        tmp = os.path.join(DATA, "classify.json.tmp")
        json.dump(self.classes, open(tmp, "w"), indent=1)
        os.replace(tmp, os.path.join(DATA, "classify.json"))

    async def refresh(self, http):
        async with self.lock:
            if time.time() - self.fetched < 300 and self.channels:
                return
            try:
                async with http.get(UPSTREAM_M3U, timeout=aiohttp.ClientTimeout(total=15)) as r:
                    r.raise_for_status()
                    text = await r.text()
            except Exception as e:
                raise upstream_error("catalog", e) from None
            header, chans = parse_m3u(text)
            if not chans and not text.lstrip("\ufeff \r\n\t").startswith("#EXTM3U"):
                log("Upstream catalog did not contain an M3U playlist")
                raise web.HTTPBadGateway(text="Expected an M3U channel list from the upstream server.")
            self.header = header
            self.channels = {c.id: c for c in chans}
            self.order = [c.id for c in chans]
            self.fetched = time.time()
            log(f"playlist: {len(chans)} channels")

    def mode(self, cid):
        if cid in FORCE_DIRECT:
            return "direct"
        if cid in FORCE_PROXY:
            return "proxy"
        return self.classes.get(cid, {}).get("mode", "direct")

    def stale(self):
        """Channels needing classification. Decisions are sticky: Jellyfin derives a channel's
        ID from its URL, so flipping a channel between direct and proxy would orphan its
        favourites/timers. Only never-classified channels, and ones whose check errored
        (retried after ERROR_RETRY), are (re)classified."""
        now = time.time()
        out = []
        for cid in self.order:
            c = self.classes.get(cid)
            if c is None or (c.get("why", "").startswith("error") and now - c.get("t", 0) > ERROR_RETRY):
                out.append(cid)
        return out

    async def classify_all(self, http, ids):
        sem = asyncio.Semaphore(8)

        async def one(cid):
            async with sem:
                ch = self.channels[cid]
                try:
                    mode, why = await asyncio.wait_for(classify(http, ch), 30)
                except Exception as e:
                    mode, why = "direct", f"error: {type(e).__name__}"
                self.classes[cid] = {"mode": mode, "why": why, "t": time.time(), "name": ch.name}

        await asyncio.gather(*(one(c) for c in ids))
        self._save()
        n = sum(1 for c in ids if self.classes[c]["mode"] == "proxy")
        log(f"classified {len(ids)} channels, {n} need the proxy")

    def ensure_classified(self, http):
        """Start background classification of stale channels (one run at a time)."""
        if self.classifying and not self.classifying.done():
            return self.classifying
        todo = self.stale()
        if todo:
            self.classifying = asyncio.create_task(self.classify_all(http, todo))
        return self.classifying


async def fetch_text(http, url, headers):
    async with http.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as r:
        r.raise_for_status()
        chain = [str(h.url) for h in r.history] + [str(r.url)]
        limit = 4 * 1024 * 1024
        body = bytearray()
        while True:
            chunk = await r.content.read(min(64 * 1024, limit + 1 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
            # HLS starts with #EXTM3U. A continuous TV stream may never reach EOF.
            if len(body) >= 512 and b"#EXTM3U" not in body[:512]:
                return str(r.url), "", chain
            if len(body) > limit:
                raise ValueError("playlist exceeds 4 MiB limit")
        return str(r.url), body.decode("utf-8", errors="replace"), chain


async def fetch_hls(http, url, headers):
    final, text, _ = await fetch_text(http, url, headers)
    text = text.lstrip("\ufeff \r\n\t")
    if not text.startswith("#EXTM3U"):
        raise ValueError("Expected an HLS playlist")
    return final, text


async def video_has_audio(http, ch, media):
    """Some channels list a separate audio playlist but also carry the same audio inside the
    video segments (e.g. Pluto-backed 10 FAST channels); those can be proxied from video alone."""
    ads = AdTracker()
    # newest programme segments first: ad segments (e.g. googlevideo) may refuse this client
    segs = [x for x in reversed(media.segments) if not x.map and not any(r.search(x.url) for r in ads.res)]
    err = None
    for seg in segs[:3]:
        try:
            async with http.get(seg.url, headers=ch.headers, timeout=aiohttp.ClientTimeout(total=20)) as r:
                r.raise_for_status()
                data = await r.read()
            if seg.key:
                async with http.get(seg.key[1], headers=ch.headers, timeout=aiohttp.ClientTimeout(total=20)) as r:
                    r.raise_for_status()
                    data = decrypt(data, await r.read(), seg.key[2], seg.seq)
        except Exception as e:
            err = e
            continue
        d = Demux()
        d.feed(data)
        return "v" in d.types() and "a" in d.types()
    if err:
        raise err
    return False


async def classify(http, ch):
    final, text, chain = await fetch_text(http, ch.url, ch.headers)
    if "#EXTM3U" not in text:
        return "direct", "not hls"
    blob = " ".join(chain)
    if "#EXT-X-STREAM-INF" in text:
        master = parse_master(text, final)
        separate_audio = any(m.get("TYPE") == "AUDIO" and m.get("URI") for m in master.media)
        if not master.variants:
            return "direct", "no variants"
        v = max(master.variants, key=lambda x: x.bandwidth)
        final, text, chain2 = await fetch_text(http, v.url, ch.headers)
        blob += " " + " ".join(chain2)
    else:
        separate_audio = False
    media = parse_media(text, final)
    if separate_audio and not await video_has_audio(http, ch, media):
        return "direct", "separate audio rendition"
    if media.has_map:
        return "direct", "fmp4 segments"
    if media.methods - {"NONE", "AES-128"}:
        return "direct", "unsupported encryption " + ",".join(media.methods)
    blob += " " + " ".join(s.url for s in media.segments)
    if SSAI_RE.search(blob):
        return "proxy", "server-side ads (" + SSAI_RE.search(blob).group(0) + ")"
    if any(s.disc for s in media.segments):
        return "proxy", "discontinuities"
    return "direct", "no ad insertion seen"


# ---------------------------------------------------------------- slate

class Slates:
    def __init__(self):
        self.mem = {}
        self.locks = {}

    async def logo(self, http, ch):
        if not ch.logo:
            return None
        path = os.path.join(DATA, "logos", re.sub(r"\W+", "_", ch.id) + ".png")
        if os.path.exists(path) and time.time() - os.path.getmtime(path) < 7 * 86400:
            return path
        try:
            async with http.get(ch.logo, timeout=aiohttp.ClientTimeout(total=10)) as r:
                r.raise_for_status()
                data = await r.read()
            open(path, "wb").write(data)
            return path
        except Exception as e:
            log_failure(f"[{ch.id}] logo download", e)
            return path if os.path.exists(path) else None

    async def get(self, http, ch, p, duration):
        fps = p["fps"]
        frames = max(1, round(duration * fps))
        key = f"{re.sub(r'[^A-Za-z0-9]+', '_', ch.id)}_{p['w']}x{p['h']}_{fps:g}_{p['prof']}_{p['level']}_{p['sr']}_{p['ch']}_{frames}"
        if key in self.mem:
            return self.mem[key]
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key in self.mem:
                return self.mem[key]
            path = os.path.join(DATA, "slates", key + ".ts")
            if os.path.exists(path):
                data = open(path, "rb").read()
            else:
                data = await self._render(http, ch, p, frames)
                open(path, "wb").write(data)
            if len(self.mem) > 200:
                self.mem.clear()
            self.mem[key] = data
            return data

    async def _render(self, http, ch, p, frames):
        w, h, fps = p["w"], p["h"], p["fps"]
        logo = await self.logo(http, ch)
        font = FONT.replace("\\", "/").replace(":", "\\:")
        txt = SLATE_TEXT.replace("'", "").replace(":", "\\:")
        layout = {1: "mono", 2: "stereo", 6: "5.1"}.get(p["ch"], "stereo")
        args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", f"color=c=0x14171c:s={w}x{h}:r={fps:g}"]
        draw = (f"drawtext=fontfile='{font}':text='{txt}':fontcolor=white@0.85:"
                f"fontsize={max(12, h // 20)}:x=(w-text_w)/2:y={int(h * 0.74)}")
        if logo:
            args += ["-loop", "1", "-i", logo]
            fc = (f"[1:v]scale={int(w * 0.45)}:{int(h * 0.4)}:force_original_aspect_ratio=decrease[lg];"
                  f"[0:v][lg]overlay=(W-w)/2:(H-h)/2-{h // 10}[b];[b]{draw},format=yuv420p[v]")
            aidx = 2
        else:
            name = ch.name.replace("'", "").replace(":", "\\:")
            fc = (f"[0:v]drawtext=fontfile='{font}':text='{name}':fontcolor=white:fontsize={h // 9}:"
                  f"x=(w-text_w)/2:y=(h-text_h)/2-{h // 10},{draw},format=yuv420p[v]")
            aidx = 1
        args += ["-f", "lavfi", "-i", f"anullsrc=r={p['sr']}:cl={layout}",
                 "-filter_complex", fc, "-map", "[v]", "-map", f"{aidx}:a",
                 "-t", f"{frames / fps:.4f}",
                 "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage",
                 "-profile:v", p["prof"], "-level:v", p["level"], "-pix_fmt", "yuv420p",
                 "-g", str(max(1, round(fps))), "-bf", "0", "-r", f"{fps:g}",
                 "-c:a", "aac", "-b:a", "96k", "-ar", str(p["sr"]), "-ac", str(p["ch"]),
                 "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "pipe:1"]
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), 60)
        if proc.returncode != 0 or not out:
            raise RuntimeError("slate ffmpeg failed: " + err.decode(errors="replace")[-400:])
        log(f"[{ch.id}] rendered slate {w}x{h}@{fps:g} {frames} frames")
        return out


# ---------------------------------------------------------------- stream session

def variant_params(v):
    p = {"w": 1280, "h": 720, "fps": 25.0, "prof": "high", "level": "3.1", "sr": 48000, "ch": 2}
    if v is None:
        return p
    m = re.match(r"(\d+)x(\d+)", v.a.get("RESOLUTION", ""))
    if m:
        p["w"], p["h"] = int(m.group(1)), int(m.group(2))
    try:
        p["fps"] = float(v.a.get("FRAME-RATE", 25)) or 25.0
    except ValueError:
        pass
    m = re.search(r"avc1\.([0-9A-Fa-f]{2})[0-9A-Fa-f]{2}([0-9A-Fa-f]{2})", v.a.get("CODECS", ""))
    if m:
        p["prof"] = {0x42: "baseline", 0x4D: "main", 0x64: "high"}.get(int(m.group(1), 16), "high")
        lv = int(m.group(2), 16)
        p["level"] = f"{lv // 10}.{lv % 10}"
    return p


class Session:
    active = {}
    OPEN_ATTEMPTS = 3
    OPEN_BACKOFF = 0.5

    def __init__(self, app, ch, sink, mux=None):
        """sink: async callable(ts_bytes, duration_seconds) receiving one output segment.
        mux: pass the previous session's Muxer to continue its timeline after a restart."""
        self.app, self.ch, self.sink = app, ch, sink
        self.http = app["http"]
        self.demux, self.slate_demux = Demux(), Demux()
        self.mux = mux or Muxer()
        # Google DAI only inserts its own (detectable) ad pods for browser-like clients; with the
        # playlist's Apple TV user-agent it leaves the unmarked broadcast ads in the programme.
        self.headers = dict(ch.headers)
        if "dai.google" in app["catalog"].classes.get(ch.id, {}).get("why", ""):
            self.headers["User-Agent"] = DEFAULT_UA
        self.ads = AdTracker([EXTRA_AD_PATTERN] if EXTRA_AD_PATTERN else [])
        self.keys = {}
        self.params = variant_params(None)
        self.media_url = None
        self.pending_disc = mux is not None
        self.probed = False
        self.in_ad = False
        self.ad_start = None
        self.ad_secs = 0.0
        self.bytes = 0
        self.started = time.time()
        self.sid = f"{ch.id}@{int(self.started)}"
        self.endlist = False
        self.error = None
        self.next_seq = None
        self.recent = deque(maxlen=HlsChannel.WINDOW)
        self.initial_media = None
        self.reset_candidate = None

    async def open(self):
        for attempt in range(self.OPEN_ATTEMPTS):
            try:
                final, text = await fetch_hls(self.http, self.ch.url, self.headers)
                break
            except (aiohttp.ClientResponseError, aiohttp.ClientConnectionError,
                    aiohttp.ClientPayloadError, OSError, asyncio.TimeoutError) as e:
                if (isinstance(e, aiohttp.ClientResponseError)
                        and e.status not in (408, 429) and not 500 <= e.status < 600):
                    raise
                if attempt == self.OPEN_ATTEMPTS - 1:
                    raise
                log_failure(f"[{self.ch.id}] initial playlist (attempt {attempt + 1})", e)
            await asyncio.sleep(self.OPEN_BACKOFF * (attempt + 1))
        if "#EXT-X-STREAM-INF" in text:
            master = parse_master(text, final)
            v = max(master.variants, key=lambda x: x.bandwidth)
            self.media_url = v.url
            self.params.update({k: val for k, val in variant_params(v).items() if k not in ("sr", "ch")})
        else:
            self.media_url = final
            return text

    async def read_media(self, text=None):
        murl = self.media_url
        if text is None:
            murl, text = await fetch_hls(self.http, murl, self.headers)
        return parse_media(text, murl)

    async def recheck(self, previous):
        candidate, previous.reset_candidate = previous.reset_candidate, None
        media = await self.read_media(await self.open())
        if media.endlist or not media.segments:
            return False
        self.next_seq = previous.next_seq
        self.recent = previous.recent.copy()
        self._resume(media)
        last = media.segments[-1].seq
        if self.next_seq is not None and last < self.next_seq:
            # A single older playlist may be stale. Wait for the lower sequence to advance.
            if not self.recent or last >= self.recent[0][1]:
                return False
            if candidate is None or last <= candidate:
                previous.reset_candidate = last
                return False
            self.next_seq = None
            self.recent.clear()
        self.initial_media = media
        return True

    def _resume(self, media):
        if self.next_seq is None or not media.segments or not self.recent:
            return
        last = media.segments[-1].seq
        if last >= self.next_seq - 1:
            return
        # URLs can rotate or repeat. Only translate a reset when the overlap agrees.
        offsets = {s.seq - seq for s in media.segments for url, seq in self.recent if s.url == url}
        if len(offsets) == 1 and 0 not in offsets:
            self.next_seq += offsets.pop()
            self.recent.clear()

    async def get_bytes(self, url):
        for attempt in range(3):
            try:
                async with self.http.get(url, headers=self.headers,
                                         timeout=aiohttp.ClientTimeout(total=20)) as r:
                    r.raise_for_status()
                    return await r.read()
            except Exception:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.5)

    async def key(self, uri):
        if uri not in self.keys:
            self.keys[uri] = await self.get_bytes(uri)
        return self.keys[uri]

    async def write(self, data, duration):
        if data:
            await self.sink(data, duration)
            self.bytes += len(data)

    def track_ad(self, isad, dur):
        if isad and not self.in_ad:
            self.in_ad, self.ad_start, self.ad_secs = True, time.time(), 0.0
            log(f"[{self.ch.id}] ad break start")
        if isad:
            self.ad_secs += dur
        if not isad and self.in_ad:
            self.in_ad = False
            rec = {"channel": self.ch.id, "start": self.ad_start, "end": time.time(),
                   "seconds": round(self.ad_secs, 2), "slate": SLATE}
            log(f"[{self.ch.id}] ad break end ({self.ad_secs:.0f}s)")
            with open(os.path.join(DATA, "adbreaks.jsonl"), "a") as f:
                f.write(json.dumps(rec) + "\n")

    async def probe(self, data):
        """Read the content's real video format so the slate matches it exactly (masters often
        omit RESOLUTION/FRAME-RATE/CODECS, and a mismatched slate can upset players)."""
        try:
            proc = await asyncio.create_subprocess_exec(
                FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                "stream=width,height,r_frame_rate,profile,level", "-of", "json", "-i", "pipe:0",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(data), 20)
            st = json.loads(out)["streams"][0]
            num, den = (int(x) for x in st["r_frame_rate"].split("/"))
            fps = round(num / den, 3) if den else 0
            prof = {"high": "high", "main": "main"}.get(str(st.get("profile", "")).lower(), "baseline"
                                                         if "baseline" in str(st.get("profile", "")).lower() else None)
            new = {"w": int(st["width"]), "h": int(st["height"])}
            if 1 <= fps <= 120:
                new["fps"] = fps
            if prof:
                new["prof"] = prof
            if st.get("level", 0) > 0:
                new["level"] = f"{st['level'] // 10}.{st['level'] % 10}"
            if any(self.params.get(k) != v for k, v in new.items()):
                log(f"[{self.ch.id}] content format {new['w']}x{new['h']}@{new.get('fps', '?')} "
                    f"{new.get('prof', '?')} {new.get('level', '?')}")
            self.params.update(new)
        except Exception as e:
            log_failure(f"[{self.ch.id}] format probe (using playlist values)", e)

    async def emit(self, seg, disc):
        isad = self.ads.is_ad(seg)
        self.track_ad(isad, seg.duration)
        if isad and SLATE:
            try:
                ts = await self.app["slates"].get(self.http, self.ch, self.params, seg.duration)
                pes = self.slate_demux.feed(ts)
                types = self.slate_demux.types()
                ct = self.demux.types()
                for k in types:  # reuse content PMT entries when codecs match -> no PMT change
                    if k in ct and ct[k][0] == types[k][0]:
                        types[k] = ct[k]
                await self.write(self.mux.segment(pes, types, True), seg.duration)
                self.pending_disc = True
                return
            except Exception as e:
                log_failure(f"[{self.ch.id}] slate (passing ad through)", e)
        if seg.map:
            log(f"[{self.ch.id}] fmp4 segment skipped")
            self.pending_disc = True
            return
        try:
            data = await self.get_bytes(seg.url)
            if seg.key:
                data = decrypt(data, await self.key(seg.key[1]), seg.key[2], seg.seq)
        except Exception as e:
            self.error = upstream_error(f"segment {seg.seq}", e)
            self.pending_disc = True
            return
        pes = self.demux.feed(data)
        if not isad and not self.probed and any(p.kind == "v" for p in pes):
            self.probed = True
            await self.probe(data)
        if not isad and "a" in self.demux.types():
            for p in pes:
                if p.kind == "a":
                    info = adts_info(p.data)
                    if info:
                        self.params["sr"], self.params["ch"] = info[0], info[1]
                    break
        output = self.mux.segment(pes, self.demux.types(), disc or self.pending_disc)
        await self.write(output, seg.duration)
        self.pending_disc = not output

    async def run(self):
        Session.active[self.sid] = self
        log(f"[{self.ch.id}] stream start ({self.ch.name})")
        try:
            initial = await self.open() if self.initial_media is None else None
            force_disc, fails = False, 0
            was_live = False
            end_pending = False
            missing_from = None
            behind_since = None
            while True:
                try:
                    if self.initial_media is not None:
                        m, self.initial_media = self.initial_media, None
                    else:
                        text, initial = initial, None
                        m = await self.read_media(text)
                except Exception as e:
                    if end_pending:
                        log_failure(f"[{self.ch.id}] ENDLIST confirmation (keeping final media)", e)
                        return
                    fails += 1
                    self.error = upstream_error(f"media playlist (attempt {fails})", e)
                    if fails >= 3:
                        await asyncio.sleep(1)
                        initial = await self.open()
                        self.next_seq, missing_from, force_disc, fails = None, None, True, 0
                    else:
                        await asyncio.sleep(1)
                    continue
                if end_pending and not m.endlist:
                    self._resume(m)
                    self.pending_disc = True
                end_pending = was_live and m.endlist
                was_live = not m.endlist
                self.endlist = m.endlist
                self.error = None
                fails = 0
                delay = max(1.0, m.target / 2)
                if not m.segments:
                    if m.endlist and not end_pending:
                        return
                    await asyncio.sleep(delay if end_pending else 1)
                    continue
                first, last = m.segments[0].seq, m.segments[-1].seq
                live_edge = max(first, last - 2)
                # ENDLIST may arrive one reload after a failed live segment. Retry only
                # the missing tail, never a gap followed by already published media.
                if m.endlist and missing_from is not None:
                    self.next_seq = missing_from
                if m.endlist and self.next_seq is not None and self.next_seq > last:
                    if not end_pending:
                        return
                    await asyncio.sleep(delay)
                    continue
                if self.next_seq is None:
                    # Only the last window of a finite source can be served.
                    self.next_seq = max(first, last - HlsChannel.WINDOW + 1) if m.endlist else live_edge
                    behind_since = None
                elif self.next_seq < first:  # we fell behind the window: skip ahead
                    log(f"[{self.ch.id}] fell behind, skipping {self.next_seq} -> {first}")
                    self.next_seq, force_disc = first, True
                elif self.next_seq > last + 1:
                    # Upstream served a stale playlist (CDN lag) - never replay what was
                    # already sent; wait for it to catch up, and only treat it as a real
                    # sequence reset if it stays behind for a minute (rejoin at live edge).
                    behind_since = behind_since or time.time()
                    if time.time() - behind_since < 60:
                        await asyncio.sleep(1)
                        continue
                    log(f"[{self.ch.id}] sequence reset {self.next_seq} -> {live_edge}")
                    self.next_seq, force_disc = live_edge, True
                behind_since = None
                new = [s for s in m.segments if s.seq >= self.next_seq]
                for s in new:
                    before = self.bytes
                    await self.emit(s, s.disc or force_disc)
                    if self.bytes != before:
                        missing_from = None
                        self.recent.append((s.url, s.seq))
                    elif end_pending:
                        missing_from = s.seq
                        break
                    elif m.endlist:
                        if self.error is None:
                            self.error = upstream_error(f"segment {s.seq}", ValueError("no playable media"))
                        return  # Don't restart or mark a truncated clip as complete.
                    elif missing_from is None:
                        missing_from = s.seq
                    force_disc = False
                    self.next_seq = s.seq + 1
                if m.endlist and not end_pending:
                    return
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise  # idle shutdown: must reach HlsChannel so it doesn't restart the session
        except Exception as e:
            self.error = upstream_error("channel", e)
        finally:
            self.track_ad(False, 0)
            Session.active.pop(self.sid, None)
            log(f"[{self.ch.id}] stream end after {time.time() - self.started:.0f}s, "
                f"{self.bytes / 1e6:.1f} MB, {self.mux.splices} splices fixed")


# ---------------------------------------------------------------- http

async def playlist(request):
    app = request.app
    cat = app["catalog"]
    await cat.refresh(app["http"])
    task = cat.ensure_classified(app["http"])
    if task and not cat.classes:
        await task  # first run ever: wait so Jellyfin gets a correct playlist
    base = f"http://{request.host}"
    Orphans.saw_tuner(base + request.path_qs, base)
    out = [cat.header]
    for cid in cat.order:
        ch = cat.channels[cid]
        out.append("")
        out.append(ch.extinf)
        out.extend(ch.opts)
        passthrough = cid not in FORCE_DIRECT and cat.classes.get(cid, {}).get("why") != "not hls"
        out.append(f"{base}/ch/{quote(cid, safe='')}.m3u8"
                   if cat.mode(cid) == "proxy" or passthrough else ch.url)
    return web.Response(text="\n".join(out) + "\n", content_type="audio/x-mpegurl")


class HlsChannel:
    """One shared upstream Session per channel, exposed to Jellyfin as a live HLS playlist
    over a sliding window of fixed segments. Jellyfin then remuxes it with ffmpeg exactly as it
    does any HLS tuner URL, client reconnects just fetch the next segment, and several viewers
    share one upstream stream. The session stops IDLE seconds after the last request."""
    live = {}
    WINDOW = 10
    IDLE = 45
    RECHECK = 10
    STARTUP = 120

    def __init__(self, app, ch):
        self.app = app
        self.ch = ch
        self.segs = deque(maxlen=self.WINDOW)
        self.seq = 0
        self.playlist_start_seq = 0
        self.target = 1
        self.last_access = time.time()
        self.ready = asyncio.Event()
        self.finished = False
        self.recheck_at = 0
        self.waiters = 0
        self.session = None
        self.task = asyncio.create_task(self._run())
        self.watch = asyncio.create_task(self._watch())

    @classmethod
    def get(cls, app, ch):
        hc = cls.live.get(ch.id)
        if hc is None or (hc.task.done() and not hc.finished):
            hc = cls.live[ch.id] = cls(app, ch)
        hc.last_access = time.time()
        return hc

    async def _add(self, data, duration):
        self.segs.append((self.seq, duration, data))
        self.seq += 1
        self.target = max(self.target, math.ceil(duration))
        if not self.session.endlist:
            self.ready.set()  # A source that started with ENDLIST publishes its window together.

    async def _run(self):
        # Restart the upstream session if it ends while viewers remain, keeping segment
        # numbers and the output timeline continuous so Jellyfin's ffmpeg never notices.
        mux = self.session.mux if self.session else None
        try:
            while True:
                session = Session(self.app, self.ch, self._add, mux)
                if self.finished:
                    try:
                        if not await session.recheck(self.session):
                            return
                    except Exception as e:
                        log_failure(f"[{self.ch.id}] final playlist recheck", e)
                        return
                    self.finished = False
                    self.playlist_start_seq = self.seq
                self.session = session
                await session.run()
                if session.endlist:
                    self.finished = session.error is None
                    break
                if session.error is not None and self.seq == self.playlist_start_seq:
                    break
                if not self.waiters and time.time() - self.last_access > self.IDLE:
                    break  # nobody is watching: don't restart
                mux = session.mux
                await asyncio.sleep(2)
        finally:
            self.recheck_at = time.monotonic() + self.RECHECK
            if not self.finished:
                if HlsChannel.live.get(self.ch.id) is self:
                    del HlsChannel.live[self.ch.id]
                self.watch.cancel()
            self.ready.set()

    async def _watch(self):
        while True:
            await asyncio.sleep(5)
            if not self.waiters and time.time() - self.last_access > self.IDLE:
                if HlsChannel.live.get(self.ch.id) is self:
                    del HlsChannel.live[self.ch.id]
                self.task.cancel()
                return

    async def playlist(self):
        self.waiters += 1
        try:
            if self.finished and self.task.done() and time.monotonic() >= self.recheck_at:
                self.ready.clear()
                self.task = asyncio.create_task(self._run())
            await asyncio.wait_for(self.ready.wait(), self.STARTUP)
        except asyncio.TimeoutError:
            if self.seq == self.playlist_start_seq:
                raise self.startup_error() from None
            self.ready.set()  # A slow finite source can now be followed like a live stream.
        finally:
            self.waiters -= 1
            self.last_access = time.time()
        segs = [item for item in self.segs if item[0] >= self.playlist_start_seq]
        if self.task.done() and not self.finished:
            raise self.startup_error()
        cid = quote(self.ch.id, safe="")
        out = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{self.target}",
               f"#EXT-X-MEDIA-SEQUENCE:{segs[0][0] if segs else self.seq}"]
        for seq, dur, _ in segs:
            out += [f"#EXTINF:{dur:.3f},", f"/seg/{cid}/{seq}.ts"]
        if self.finished:
            out.append("#EXT-X-ENDLIST")
        return "\n".join(out) + "\n"

    def startup_error(self):
        headers = {"Retry-After": "2"}
        if self.session and self.session.error is not None:
            error = self.session.error
            return type(error)(text=error.text, headers=headers)
        return web.HTTPServiceUnavailable(text="Waiting for the first playable segment. Retry shortly.",
                                          headers=headers)

    def segment(self, seq):
        self.last_access = time.time()
        for s, _, data in self.segs:
            if s == seq:
                return data
        return None


async def lookup(request):
    app = request.app
    cid = unquote(request.match_info["cid"])
    cat = app["catalog"]
    if cid not in cat.channels:
        cat.fetched = 0
        await cat.refresh(app["http"])
    ch = cat.channels.get(cid)
    if not ch:
        raise web.HTTPNotFound(text="unknown channel")
    return ch


async def channel_hls(request):
    ch = await lookup(request)
    await Orphans.admit(request.app, ch)
    if request.app["catalog"].mode(ch.id) != "proxy":
        return await passthrough(request, ch, ch.url)
    text = await HlsChannel.get(request.app, ch).playlist()
    return web.Response(text=text, content_type="application/vnd.apple.mpegurl",
                        headers={"Cache-Control": "no-cache"})


URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
# Process-local key: nested links survive reloads, but restart requires refetching /ch/.
_PLAYLIST_TOKEN_KEY = os.urandom(32)


def b64(url):
    return base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


def unb64(token):
    return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()


def playlist_signature(cid, payload):
    return hmac.digest(_PLAYLIST_TOKEN_KEY, (cid + "\0" + payload).encode(), "sha256").hex()


def playlist_token(cid, url):
    payload = b64(url)
    return payload + "." + playlist_signature(cid, payload)


def playlist_url(cid, token):
    payload, signature = token.rsplit(".", 1)
    if not signature.isascii() or not hmac.compare_digest(signature, playlist_signature(cid, payload)):
        raise ValueError("invalid playlist signature")
    return unb64(payload)


async def passthrough(request, ch, url):
    """Serve an untouched channel's playlists through the proxy, so every reload passes here
    (segments still come straight from the source). Nested playlists (variants, audio and
    subtitle renditions) are routed back through /pt/; segments, keys and maps become absolute."""
    headers = {"User-Agent": request.headers.get("User-Agent") or ch.headers["User-Agent"]}
    if "Referer" in ch.headers:
        headers["Referer"] = ch.headers["Referer"]
    try:
        final, text = await fetch_hls(request.app["http"], url, headers)
    except Exception as e:
        raise upstream_error("pass-through playlist", e) from None
    master = "#EXT-X-STREAM-INF" in text
    cid = quote(ch.id, safe="")
    nested = lambda u: f"/pt/{cid}/{playlist_token(ch.id, urljoin(final, u))}.m3u8"
    out = []
    for line in text.splitlines():
        l = line.strip()
        if not l:
            out.append(line)
        elif not l.startswith("#"):
            out.append(nested(l) if master else urljoin(final, l))
        elif l.startswith("#EXT-X-MEDIA:") and master:
            out.append(URI_ATTR_RE.sub(lambda m: f'URI="{nested(m.group(1))}"', line))
        elif "URI=" in l:
            out.append(URI_ATTR_RE.sub(lambda m: f'URI="{urljoin(final, m.group(1))}"', line))
        else:
            out.append(line)
    return web.Response(text="\n".join(out) + "\n", content_type="application/vnd.apple.mpegurl",
                        headers={"Cache-Control": "no-cache"})


async def nested_playlist(request):
    try:
        url = playlist_url(unquote(request.match_info["cid"]), request.match_info["token"])
    except ValueError:
        raise web.HTTPNotFound(text="bad playlist token")
    ch = await lookup(request)
    await Orphans.admit(request.app, ch)
    return await passthrough(request, ch, url)


class Orphans:
    """Cuts off live streams that Jellyfin no longer accounts for.

    Every request for a channel is noted. Once a minute Jellyfin is asked what is legitimately in
    use (playback sessions and recordings in progress). A channel that keeps being requested but
    isn't in use for ORPHAN_STRIKES checks in a row is refused from then on. The leftover ffmpeg
    (e.g. after Jellyfin crashed or was force-stopped) then runs out of playlist and exits. A
    refused channel is let in again as soon as Jellyfin shows it in use, or once it goes quiet."""
    QUIET = 30  # seconds without requests = stream no longer being pulled (HLS reloads every few s)
    last_req = {}
    strikes = {}
    blocked = set()

    @classmethod
    def enabled(cls):
        return bool(JELLYFIN_URL and JELLYFIN_API_KEY)

    TUNERS = os.path.join(DATA, "tuners.json")
    try:  # tuner URL Jellyfin fetched the playlist from -> base of our stream URLs
        with open(TUNERS) as f:
            tuners = json.load(f)
    except Exception:
        tuners = {}

    @classmethod
    def saw_tuner(cls, url, base):
        if cls.tuners.get(url) != base:
            cls.tuners[url] = base
            with open(cls.TUNERS, "w") as f:
                json.dump(cls.tuners, f)

    @classmethod
    def jf_ids(cls, ch):
        """Jellyfin's item Ids for this channel: MD5 of type name + "emby" + the channel's
        ExternalId ("m3u_" + hash of tuner URL + hash of stream URL) + "4", as a .NET Guid."""
        def g(s):
            d = hashlib.md5(s.encode("utf-16-le")).digest()
            return uuid.UUID(bytes_le=d).hex
        ids = set()
        for tuner, base in cls.tuners.items():
            ext = "m3u_" + g(tuner) + g(f"{base}/ch/{quote(ch.id, safe='')}.m3u8")
            ids.add(g("MediaBrowser.Controller.LiveTv.LiveTvChannel" + "emby" + ext + "4"))
        return ids

    @classmethod
    async def in_use(cls, http):
        """(channel item Ids, names) Jellyfin is using, or None if Jellyfin can't be asked."""
        h = {"Authorization": f'MediaBrowser Token="{JELLYFIN_API_KEY}"'}
        ids, names = set(), set()
        try:
            async with http.get(f"{JELLYFIN_URL}/Sessions", headers=h,
                                timeout=aiohttp.ClientTimeout(total=10)) as r:
                r.raise_for_status()
                for sess in await r.json():
                    item = sess.get("NowPlayingItem") or {}
                    if item.get("Type") == "TvChannel" and item.get("Id"):
                        ids.add(item["Id"].replace("-", "").lower())
                    if item.get("ChannelId"):
                        ids.add(item["ChannelId"].replace("-", "").lower())
                    for k in ("Name", "ChannelName"):
                        if item.get(k):
                            names.add(item[k])
            async with http.get(f"{JELLYFIN_URL}/LiveTv/Timers", params={"IsActive": "true"}, headers=h,
                                timeout=aiohttp.ClientTimeout(total=10)) as r:
                r.raise_for_status()
                for t in (await r.json()).get("Items", []):
                    if t.get("ChannelId"):
                        ids.add(t["ChannelId"].replace("-", "").lower())
                    if t.get("ChannelName"):
                        names.add(t["ChannelName"])
        except Exception as e:
            log(f"orphan check: can't ask Jellyfin ({type(e).__name__}: {e}); skipping")
            return None
        return ids, names

    @classmethod
    def used(cls, ch, seen):
        ids, names = seen
        return ch.name in names or bool(cls.jf_ids(ch) & ids)

    @classmethod
    async def admit(cls, app, ch):
        cls.last_req[ch.id] = time.time()
        if ch.id not in cls.blocked:
            return
        seen = await cls.in_use(app["http"])  # a real viewer may have just started it
        if seen is None or cls.used(ch, seen):
            cls.release(ch.id, "now in use")
            return
        raise web.HTTPNotFound(text="stream not in use by Jellyfin")

    @classmethod
    def release(cls, cid, why):
        cls.blocked.discard(cid)
        cls.strikes.pop(cid, None)
        log(f"[{cid}] orphan block lifted ({why})")

    @classmethod
    async def run(cls, app):
        log(f"orphan cleanup on: checking {JELLYFIN_URL} every {ORPHAN_CHECK_SECONDS}s, "
            f"cut off after {ORPHAN_STRIKES} misses")
        while True:
            await asyncio.sleep(ORPHAN_CHECK_SECONDS)
            try:
                await cls.check(app)
            except Exception as e:
                log(f"orphan check failed: {type(e).__name__}: {e}")

    @classmethod
    async def check(cls, app):
        now = time.time()
        for cid in list(cls.blocked):
            if now - cls.last_req.get(cid, 0) > cls.QUIET:
                cls.release(cid, "requests stopped")
        active = [cid for cid, t in cls.last_req.items() if now - t < cls.QUIET and cid not in cls.blocked]
        for cid in [c for c in cls.strikes if c not in active]:
            cls.strikes.pop(cid)
        if not active:
            return
        seen = await cls.in_use(app["http"])
        if seen is None:
            return
        cat = app["catalog"]
        known = set()
        for ch in cat.channels.values():
            known |= cls.jf_ids(ch)
        unknown = seen[0] - known
        if unknown:  # Jellyfin is playing a channel we can't map: don't risk cutting a viewer
            log(f"orphan check: Jellyfin is using channel(s) not matched to this playlist "
                f"({', '.join(sorted(unknown))}); skipping")
            return
        for cid in active:
            ch = cat.channels.get(cid)
            if ch is None or cls.used(ch, seen):
                cls.strikes.pop(cid, None)
                continue
            cls.strikes[cid] = cls.strikes.get(cid, 0) + 1
            log(f"[{cid}] requested but not in use by Jellyfin ({cls.strikes[cid]}/{ORPHAN_STRIKES})")
            if cls.strikes[cid] >= ORPHAN_STRIKES:
                cls.blocked.add(cid)
                log(f"[{cid}] cut off: nothing in Jellyfin is using it (leftover stream)")
                hc = HlsChannel.live.get(cid)
                if hc:
                    hc.task.cancel()


async def segment(request):
    cid = unquote(request.match_info["cid"])
    if cid in Orphans.blocked:
        raise web.HTTPNotFound(text="stream not in use by Jellyfin")
    Orphans.last_req[cid] = time.time()
    hc = HlsChannel.live.get(cid)
    data = hc.segment(int(request.match_info["seq"])) if hc else None
    if data is None:
        raise web.HTTPNotFound(text="segment not available")
    return web.Response(body=data, content_type="video/mp2t")


async def channel_ts(request):
    """Legacy single continuous TS stream (kept for testing / old Jellyfin channel URLs)."""
    ch = await lookup(request)
    resp = web.StreamResponse(headers={"Content-Type": "video/mp2t", "Cache-Control": "no-cache"})
    await resp.prepare(request)
    if request.method == "HEAD":
        return resp

    async def sink(data, duration):
        await resp.write(data)

    await Session(request.app, ch, sink).run()
    return resp


async def status(request):
    cat = request.app["catalog"]
    try:
        tail = open(os.path.join(DATA, "adbreaks.jsonl")).read().splitlines()[-20:]
    except FileNotFoundError:
        tail = []
    return web.json_response({
        "channels": {cid: {**cat.classes.get(cid, {}), "mode": cat.mode(cid)} for cid in cat.order},
        "active": [{"channel": s.ch.id, "seconds": round(time.time() - s.started), "mb": round(s.bytes / 1e6, 1),
                    "splices": s.mux.splices, "in_ad": s.in_ad} for s in Session.active.values()],
        "recent_ad_breaks": [json.loads(x) for x in tail],
    })


async def on_start(app):
    app["http"] = aiohttp.ClientSession(headers={"User-Agent": DEFAULT_UA})
    app["catalog"] = Catalog()
    app["slates"] = Slates()
    try:
        await app["catalog"].refresh(app["http"])
        app["catalog"].ensure_classified(app["http"])
    except Exception as e:
        log_failure("startup catalog", e)
    if Orphans.enabled():
        app["orphans"] = asyncio.create_task(Orphans.run(app))
    else:
        log("orphan cleanup off (set JELLYFIN_URL and JELLYFIN_API_KEY to enable)")


async def on_stop(app):
    await app["http"].close()


def main():
    app = web.Application()
    app.router.add_get("/playlist.m3u", playlist)
    app.router.add_get("/ch/{cid}.m3u8", channel_hls)
    app.router.add_get("/ch/{cid}.ts", channel_ts)
    app.router.add_get("/seg/{cid}/{seq}.ts", segment)
    app.router.add_get("/pt/{cid}/{token}.m3u8", nested_playlist)
    app.router.add_get("/status", status)
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    log(f"hls-normaliser on :{PORT}, slate={'on' if SLATE else 'off'}")
    web.run_app(app, port=PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()
