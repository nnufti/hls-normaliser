"""MPEG-TS demux / restamp / remux.

Takes whole HLS segments (decrypted MPEG-TS), keeps the first video and first audio
elementary stream, and re-muxes them onto fixed PIDs with a continuous timeline:
  * stable PIDs, PAT and PMT no matter what PIDs the source (or an ad) uses
  * PTS/DTS rewritten so the output never jumps or resets at splice points
  * fresh continuity counters, PCR generated on the video PID
Everything else (ID3, SCTE-35, subtitles, ...) is dropped.
"""

TS = 188
WRAP = 1 << 33
VPID, APID, PMTPID = 0x100, 0x101, 0x1000
VIDEO_TYPES = {0x01, 0x02, 0x10, 0x1B, 0x24}
AUDIO_TYPES = {0x03, 0x04, 0x0F, 0x11, 0x81, 0x87}
NO_OPT_HDR = {0xBC, 0xBE, 0xBF, 0xF0, 0xF1, 0xFF, 0xF2, 0xF8}


def _crc_table():
    t = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7) if c & 0x80000000 else (c << 1)
        t.append(c & 0xFFFFFFFF)
    return t


_CRC = _crc_table()


def crc32_mpeg(data):
    c = 0xFFFFFFFF
    for b in data:
        c = ((c << 8) & 0xFFFFFFFF) ^ _CRC[((c >> 24) ^ b) & 0xFF]
    return c


def rd_ts(b, o):
    return (((b[o] >> 1) & 7) << 30) | (b[o + 1] << 22) | ((b[o + 2] >> 1) << 15) | (b[o + 3] << 7) | (b[o + 4] >> 1)


def wr_ts(b, o, ts):
    b[o] = (b[o] & 0xF0) | ((ts >> 29) & 0x0E) | 1
    b[o + 1] = (ts >> 22) & 0xFF
    b[o + 2] = ((ts >> 14) & 0xFE) | 1
    b[o + 3] = (ts >> 7) & 0xFF
    b[o + 4] = ((ts << 1) & 0xFE) | 1


def _is_audio_private(es_info):
    """stream_type 0x06 is audio only if a descriptor says AC-3/E-AC-3/AAC."""
    i = 0
    while i + 2 <= len(es_info):
        tag, ln = es_info[i], es_info[i + 1]
        body = es_info[i + 2:i + 2 + ln]
        if tag in (0x6A, 0x7A, 0x7C):
            return True
        if tag == 0x05 and body[:4] in (b"AC-3", b"EAC3"):
            return True
        i += 2 + ln
    return False


class Pes:
    __slots__ = ("kind", "data", "pos")

    def __init__(self, kind, data, pos):
        self.kind, self.data, self.pos = kind, data, pos

    def has_header(self):
        d = self.data
        if len(d) < 6 or d[:3] != b"\x00\x00\x01":
            return False
        if d[3] in NO_OPT_HDR:
            return True
        if len(d) < 9 or len(d) < 9 + d[8]:
            return False
        # The advertised timestamps must fit before the elementary stream payload.
        flags = d[7] >> 6
        return flags == 0 or (flags == 2 and d[8] >= 5) or (flags == 3 and d[8] >= 10)


class Demux:
    """Stateful demuxer; state (PMT/stream choice) survives between segments."""

    def __init__(self):
        self.pmt_pid = None
        self.streams = {}  # pid -> (kind 'v'/'a', stream_type, es_info)
        self.psi = {}

    def _section(self, pid, pkt_payload, pusi):
        if not pkt_payload:
            return None
        if pusi:
            ptr = pkt_payload[0]
            if ptr + 1 >= len(pkt_payload):
                self.psi.pop(pid, None)
                return None
            self.psi[pid] = bytearray(pkt_payload[1 + ptr:])
        elif pid in self.psi:
            self.psi[pid] += pkt_payload
        else:
            return None
        buf = self.psi[pid]
        if len(buf) < 3:
            return None
        ln = ((buf[1] & 0x0F) << 8) | buf[2]
        if len(buf) < 3 + ln:
            return None
        del self.psi[pid]
        return bytes(buf[:3 + ln])

    def _pat(self, sec):
        if len(sec) < 12 or sec[0] != 0x00:
            return
        end = len(sec) - 4
        i = 8
        while i + 4 <= end:
            prog = (sec[i] << 8) | sec[i + 1]
            pid = ((sec[i + 2] & 0x1F) << 8) | sec[i + 3]
            if prog != 0:
                self.pmt_pid = pid
                return
            i += 4

    def _pmt(self, sec):
        if len(sec) < 16 or sec[0] != 0x02:
            return
        end = len(sec) - 4
        pil = ((sec[10] & 0x0F) << 8) | sec[11]
        i = 12 + pil
        video = audio = None
        while i + 5 <= end:
            st = sec[i]
            pid = ((sec[i + 1] & 0x1F) << 8) | sec[i + 2]
            eil = ((sec[i + 3] & 0x0F) << 8) | sec[i + 4]
            es_info = bytes(sec[i + 5:i + 5 + eil])
            if video is None and st in VIDEO_TYPES:
                video = (pid, ("v", st, es_info))
            elif audio is None and (st in AUDIO_TYPES or (st == 0x06 and _is_audio_private(es_info))):
                audio = (pid, ("a", st, es_info))
            i += 5 + eil
        self.streams = dict(x for x in (video, audio) if x)

    def feed(self, data):
        """Demux one complete segment. Returns list[Pes] in source order."""
        out, cur = [], {}
        n = len(data)
        i = 0
        while i + TS <= n:
            if data[i] != 0x47:
                j = data.find(b"\x47", i + 1)
                if j < 0:
                    break
                i = j
                continue
            h1, h2, h3 = data[i + 1], data[i + 2], data[i + 3]
            pid = ((h1 & 0x1F) << 8) | h2
            pusi = bool(h1 & 0x40)
            afc = (h3 >> 4) & 3
            p = i + 4
            if afc == 3:
                p += 1 + data[i + 4]
            if (h1 & 0x80) or (h3 & 0xC0) or afc == 0 or p >= i + TS:
                # Never join payloads across a damaged or scrambled packet.
                self.psi.pop(pid, None)
                cur.pop(pid, None)
                i += TS
                continue
            if afc == 2:  # adaptation only
                i += TS
                continue
            payload = data[p:i + TS]
            if pid == 0:
                sec = self._section(pid, payload, pusi)
                if sec:
                    self._pat(sec)
            elif pid == self.pmt_pid:
                sec = self._section(pid, payload, pusi)
                if sec:
                    self._pmt(sec)
            elif pid in self.streams:
                kind = self.streams[pid][0]
                if pusi:
                    if pid in cur:
                        out.append(cur.pop(pid))
                    cur[pid] = Pes(kind, bytearray(payload), i)
                elif pid in cur:
                    cur[pid].data += payload
            i += TS
        out.extend(cur.values())
        out.sort(key=lambda x: x.pos)
        return [p for p in out if p.has_header()]

    def types(self):
        return {k: (st, info) for (k, st, info) in self.streams.values()}


def pes_times(d):
    """(pts, dts) raw 33-bit values or None."""
    if d[3] in NO_OPT_HDR or len(d) < 14:
        return None, None
    f = d[7] >> 6
    pts = rd_ts(d, 9) if f & 2 else None
    dts = rd_ts(d, 14) if f == 3 and len(d) >= 19 else pts
    return pts, dts


def _unwrap(raw, ref):
    return raw + round((ref - raw) / WRAP) * WRAP


def _is_keyframe(d, st):
    hl = 9 + d[8] if len(d) > 9 else len(d)
    i = hl
    end = min(len(d), hl + 65536)
    while True:
        i = d.find(b"\x00\x00\x01", i, end)
        if i < 0 or i + 3 >= end:
            return False
        nal = d[i + 3]
        if st == 0x24:
            if 16 <= ((nal >> 1) & 0x3F) <= 21:
                return True
        elif nal & 0x1F == 5:
            return True
        i += 3


class Muxer:
    """Restamps PES onto a continuous output timeline and packetizes to TS."""

    START = 10 * 90000  # output timeline starts at 10 s
    JUMP = 2 * 90000  # an untagged jump bigger than this is treated as a splice

    def __init__(self):
        self.cc = {}
        self.offset = None
        self.in_ref = None
        self.max_out = {}
        self.last_raw = {}
        self.dur = {"v": 3600, "a": 1920}
        self.types = None
        self.pmt_version = 0
        self.last_pcr = -1
        self.out_end = None
        self.splices = 0

    # ---------- packetizing ----------
    def _cc(self, pid):
        c = self.cc.get(pid, 15)
        c = (c + 1) & 15
        self.cc[pid] = c
        return c

    def _psi_packet(self, pid, section):
        payload = b"\x00" + section
        pkt = bytes([0x47, 0x40 | (pid >> 8), pid & 0xFF, 0x10 | self._cc(pid)]) + payload
        return pkt + b"\xFF" * (TS - len(pkt))

    def _pat_pmt(self, types):
        pat = bytearray([0x00, 0xB0, 0, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01, 0xE0 | (PMTPID >> 8), PMTPID & 0xFF])
        pat[1] = 0xB0 | ((len(pat) + 4 - 3) >> 8)
        pat[2] = (len(pat) + 4 - 3) & 0xFF
        pat += crc32_mpeg(pat).to_bytes(4, "big")
        pcr_pid = VPID if "v" in types else APID
        pmt = bytearray([0x02, 0, 0, 0x00, 0x01, 0xC1 | ((self.pmt_version & 0x1F) << 1), 0x00, 0x00,
                         0xE0 | (pcr_pid >> 8), pcr_pid & 0xFF, 0xF0, 0x00])
        for kind, pid in (("v", VPID), ("a", APID)):
            if kind in types:
                st, info = types[kind]
                pmt += bytes([st, 0xE0 | (pid >> 8), pid & 0xFF, 0xF0 | (len(info) >> 8), len(info) & 0xFF]) + info
        ln = len(pmt) + 4 - 3
        pmt[1] = 0xB0 | (ln >> 8)
        pmt[2] = ln & 0xFF
        pmt += crc32_mpeg(pmt).to_bytes(4, "big")
        return self._psi_packet(0, bytes(pat)) + self._psi_packet(PMTPID, bytes(pmt))

    def _packetize(self, pid, data, pcr=None, rai=False):
        out = bytearray()
        n = len(data)
        pos = 0
        first = True
        while pos < n:
            af = b""
            if first and pcr is not None:
                b = pcr // 300
                e = pcr % 300
                af = bytes([0x10 | (0x40 if rai else 0),
                            (b >> 25) & 0xFF, (b >> 17) & 0xFF, (b >> 9) & 0xFF, (b >> 1) & 0xFF,
                            ((b & 1) << 7) | 0x7E | (e >> 8), e & 0xFF])
            room = 184 - (1 + len(af) if af else 0)
            chunk = n - pos
            if chunk < room:
                stuff = room - chunk
                if af:
                    af = af + b"\xFF" * stuff
                elif stuff == 1:
                    af = None  # adaptation field of length 0
                else:
                    af = b"\x00" + b"\xFF" * (stuff - 2)
                take = chunk
            else:
                take = room
            if af is None:
                hdr = bytes([0x47, (0x40 if first else 0) | (pid >> 8), pid & 0xFF, 0x30 | self._cc(pid), 0])
            elif af:
                hdr = bytes([0x47, (0x40 if first else 0) | (pid >> 8), pid & 0xFF, 0x30 | self._cc(pid), len(af)]) + af
            else:
                hdr = bytes([0x47, (0x40 if first else 0) | (pid >> 8), pid & 0xFF, 0x10 | self._cc(pid)])
            out += hdr
            out += data[pos:pos + take]
            pos += take
            first = False
        return out

    # ---------- restamping ----------
    def segment(self, pes_list, types, discontinuity=False):
        """Restamp + mux one segment's PES list. Returns TS bytes."""
        timed = []
        firsts = {}
        for p in pes_list:
            pts, dts = pes_times(p.data)
            if pts is None:
                timed.append((p, None, None))
                continue
            if self.in_ref is None:
                self.in_ref = dts
            pe = _unwrap(pts, self.in_ref)
            de = _unwrap(dts, self.in_ref)
            self.in_ref = de
            timed.append((p, pe, de))
            firsts.setdefault(p.kind, de)
        if not firsts:
            return b""
        seg_min = min(firsts.values())
        if self.offset is None:
            self.offset = self.START - seg_min
        else:
            cand = seg_min + self.offset
            if discontinuity or abs(cand - self.out_end) > self.JUMP:
                self.offset = self.out_end - seg_min
                self.splices += 1
                # a splice also invalidates per-stream duration estimates' last values
                self.last_raw.clear()

        out = bytearray()
        if types != self.types:
            if self.types is not None:
                self.pmt_version = (self.pmt_version + 1) & 0x1F
            self.types = dict(types)
        out += self._pat_pmt(self.types)

        for p, pe, de in timed:
            d = p.data
            pcr = None
            if pe is not None:
                po = pe + self.offset
                do = de + self.offset
                f = d[7] >> 6
                wr_ts(d, 9, po % WRAP)
                if f == 3:
                    wr_ts(d, 14, do % WRAP)
                k = p.kind
                if k in self.last_raw:
                    diff = pe - self.last_raw[k]
                    if 0 < diff < 90000:  # audio: last PES length; video: smallest frame step
                        self.dur[k] = diff if k == "a" else min(self.dur[k], diff)
                self.last_raw[k] = pe
                if po > self.max_out.get(k, -1):
                    self.max_out[k] = po
                if k == ("v" if "v" in self.types else "a"):
                    c = max(do - 63000, 0) * 300
                    if c <= self.last_pcr:
                        c = self.last_pcr + 1
                    self.last_pcr = c
                    pcr = c % (WRAP * 300)
            pid = VPID if p.kind == "v" else APID
            rai = p.kind == "v" and pcr is not None and _is_keyframe(d, self.types.get("v", (0x1B,))[0])
            out += self._packetize(pid, d, pcr, rai)

        self.out_end = max(self.max_out[k] + self.dur[k] for k in self.max_out)
        return bytes(out)


def adts_info(pes_data):
    """(sample_rate, channels, profile) from the first ADTS header in an audio PES, or None."""
    hl = 9 + pes_data[8] if len(pes_data) > 9 else 0
    i = pes_data.find(b"\xFF", hl)
    while 0 <= i < len(pes_data) - 7:
        if pes_data[i + 1] & 0xF6 == 0xF0:
            prof = (pes_data[i + 2] >> 6) + 1
            sfi = (pes_data[i + 2] >> 2) & 0xF
            ch = ((pes_data[i + 2] & 1) << 2) | (pes_data[i + 3] >> 6)
            rates = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350]
            if sfi < len(rates) and ch:
                return rates[sfi], ch, prof
        i = pes_data.find(b"\xFF", i + 1)
    return None
